# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Runs the old selector, turbo-discover.js, on a scratch tree and builds a `generated` replay case from it.

A case starts from a list of mutations to a clean tree at a base commit. The scratch tree applies them on disk and
commits them with plumbing, which runs no hooks and signs nothing: the commit never leaves the scratch worktree.
Then, for every stage and both full-pass values:

- the paths filters of the `changes` job decide whether the backend jobs start and set LEGACY_CHANGED and
  SCHEMA_CHANGED, evaluated with the vendored paths-filter action's own matching rules;
- turbo-discover.js runs from the tree with the environment ci-backend.yml gives it at that stage;
- WorkflowGuards turns its result into the jobs the workflow would start, as record.py's OldSide does for a run.

Turbo answers are cached per commit, so the slow affected query runs once per case. Hoglint's answer comes from a
real `hoglint watched --map` run: once for the base tree, and again for the head tree when a mutation adds,
deletes or renames a Python file or edits an import, since only then can the watched sets or the import map
differ. The selector does not run: a SelectorScenario writes the selector artifact both sides read, so both plan
from the same evidence. The case then holds the diff, the unit inventory, the evidence and the old answers, and
replays without the tree.
"""

import os
import re
import json
import runpy
import random
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any

from record import (
    DJANGO_VARIANT_FILES,
    FIXED_DATE,
    GIT,
    SCHEMA_TRIGGERS,
    UPSTREAM_URL,
    Checkout,
    DiscoverLog,
    EvidenceBuilder,
    refuse_untrusted_revision,
    run,
    run_z,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TURBO = REPO_ROOT / "node_modules" / ".bin" / "turbo"
WORKFLOW = ".depot/workflows/ci-backend.yml"
FORCE_LABEL = "run-ci-backend"
QUEUE_HEAD = "trunk-merge/pr-1/simulated"
STAGE_SOURCE = "generated"
# A case also names the commit where its base left master, so a reader can check that commit out.
PUBLIC_MASTER = "origin/master"
# Mutations after which Hoglint's answer for the base tree may no longer hold for the head tree.
GRAPH_CHANGING = ("add", "delete", "rename", "add_import", "drop_import", "delete_unit")
SCHEMA_JSON = "frontend/src/queries/schema.json"
QUARANTINE_FILE = ".test_quarantine.json"
# The identity and date of every simulated head. Fixed values give the same tree the same head SHA on any machine,
# so the turbo cache, keyed on that SHA, answers a repeated build such as a shrink trial. CI runners also have no git
# identity of their own.
COMMIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "PostMono simulation",
    "GIT_AUTHOR_EMAIL": "postmono-simulation@example.com",
    "GIT_AUTHOR_DATE": "2026-12-01T12:00:00Z",
    "GIT_COMMITTER_NAME": "PostMono simulation",
    "GIT_COMMITTER_EMAIL": "postmono-simulation@example.com",
    "GIT_COMMITTER_DATE": "2026-12-01T12:00:00Z",
}
# The day turbo-discover.js sees as today (RECORD_NOW), and an expiry date after it for added quarantine entries.
TODAY = "2026-12-01"
QUARANTINE_EXPIRES = "2026-12-31"
# A single-line import at column 0, which a mutation can drop without breaking the syntax of the lines after it.
IMPORT_LINE = re.compile(r"^(?:from\s+([\w.]+)\s+import\s+[^(\\]+?|import\s+([\w.]+)(?:\s+as\s+\w+)?)\s*(?:#.*)?$")


def imported_module(line: str) -> str | None:
    """The module a single-line import at column 0 names, or None for any other line."""
    match = IMPORT_LINE.match(line.rstrip("\n"))
    if match is None:
        return None
    return match.group(1) or match.group(2)


# Caches turbo's answers per commit and arguments. The affected query reads the whole working tree, and every
# stage of a case asks it the same question.
TURBO_SHIM = """#!/bin/bash
key=$( (git rev-parse HEAD; printf '%s\\n' "$@") | shasum | cut -c1-40)
cache="$POSTMONO_SIM_TURBO_CACHE/$key"
if [[ -f "$cache.out" ]]; then cat "$cache.out"; exit 0; fi
"{turbo}" "$@" > "$cache.tmp"
status=$?
if [[ $status -eq 0 ]]; then mv "$cache.tmp" "$cache.out"; cat "$cache.out"; else cat "$cache.tmp"; rm -f "$cache.tmp"; fi
exit $status
"""

# Serves the Hoglint answer of the current case to turbo-discover.js, which runs `uv run ... --out X` and reads the
# closure and the product graph from that one format 2 answer.
UV_SHIM = """#!/bin/bash
prev=""
for arg in "$@"; do
  [[ "$prev" == "--out" ]] && cp "$POSTMONO_SIM_HOGLINT/watched.json" "$arg"
  prev="$arg"
done
[[ -f "$POSTMONO_SIM_HOGLINT/watched.json" ]]
"""

# Evaluates the `changes` job's filters with the vendored paths-filter rules: `!` patterns veto, the rest are OR-ed
# includes, picomatch with dot: true, and a `status: pattern` entry matches only files with that change status.
FILTERS_SCRIPT = """
const fs = require('fs')
const yaml = require('js-yaml')
const picomatch = require('picomatch')
const [workflowFile, changesFile] = process.argv.slice(1)
const workflow = yaml.load(fs.readFileSync(workflowFile, 'utf-8'))
const step = workflow.jobs.changes.steps.find((s) => s.uses === './.depot/actions/paths-filter')
const filters = yaml.load(step.with.filters)
const changes = JSON.parse(fs.readFileSync(changesFile, 'utf-8'))
const negated = (pattern) => picomatch.scan(pattern).negated
const rule = (status, pattern) => {
    const isNegated = negated(pattern)
    const matcher = picomatch(isNegated ? pattern.slice(1) : pattern, { dot: true })
    return { status, negated: isNegated, matches: (file) => (!status || status.includes(file.status)) && matcher(file.filename) }
}
const rules = (item) => {
    if (Array.isArray(item)) return item.flatMap(rules)
    if (typeof item === 'string') return [rule(null, item)]
    return Object.entries(item).flatMap(([key, pattern]) =>
        [pattern].flat().map((p) => rule(key.split('|').map((s) => s.trim().toLowerCase()), p))
    )
}
const result = {}
for (const [name, item] of Object.entries(filters)) {
    const all = rules(item)
    const includes = all.filter((r) => !r.negated)
    const excludes = all.filter((r) => r.negated)
    result[name] = changes.some(
        (file) => (includes.length === 0 || includes.some((r) => r.matches(file))) && !excludes.some((r) => r.matches(file))
    )
}
process.stdout.write(JSON.stringify(result))
"""
GIT_STATUS_NAMES = {"A": "added", "M": "modified", "D": "removed", "T": "modified"}

# The lib cascade of turbo-discover.js, run through its exported functions in the same order as its main block.
# parseTurboTasks, getAllProducts, importDependentProducts and productToModule are not exported, so their short
# bodies are repeated here from the exported parts.
# Prints null when no changed file is in a lib package, and `reached: null` when the dependent cascade is unknown.
LIBS_SCRIPT = """
const fs = require('fs')
const path = require('path')
const { execFileSync } = require('child_process')
const discover = require(path.resolve('.github/scripts/turbo-discover.js'))
const PRODUCT_PREFIX = '@posthog/products-'

function turbo(args) {
    return JSON.parse(execFileSync('turbo', args, { encoding: 'utf-8', maxBuffer: 50 * 1024 * 1024 }))
}

function answer(base, head, changed) {
    const testTasks = turbo(['run', 'backend:test', '--dry-run=json']).tasks.filter((t) => !/NONEXISTENT/.test(t.command))
    const libDirectories = testTasks.filter((t) => !t.package.startsWith(PRODUCT_PREFIX)).map((t) => t.directory)
    if (!changed.some((file) => libDirectories.some((directory) => file.startsWith(`${directory}/`)))) {
        return null
    }
    const allProductSet = new Set(
        testTasks.map((t) => t.package).filter((p) => p.startsWith(PRODUCT_PREFIX)).map((p) => p.slice(PRODUCT_PREFIX.length))
    )
    const affected = turbo(['query', 'affected', '--tasks', 'backend:test', '--base', base, '--head', head])
    const directConsumers = new Set()
    let django = false
    for (const lib of discover.getAffectedLibPackages(testTasks, affected.data.affectedTasks.items)) {
        const libModule = discover.libImportName(lib.directory)
        for (const importer of discover.productsImportingModule(libModule).filter((p) => allProductSet.has(p))) {
            directConsumers.add(importer)
        }
        if (discover.coreFilesImportingModule(libModule).length > 0) {
            django = true
        }
    }
    if (directConsumers.size === 0) {
        return { reached: [], django }
    }
    const deleted = discover.deletedProductPythonFiles()
    const importGraph = deleted !== null && deleted.length === 0 ? discover.loadImportGraph() : null
    if (importGraph === null) {
        return { reached: null, django: true }
    }
    const cascaded = discover.importDependents([...directConsumers], importGraph).filter((p) => allProductSet.has(p))
    const reached = [...new Set([...directConsumers, ...cascaded])].sort()
    const isolated = discover.loadWatchedSets().isolated
    if (reached.some((p) => !isolated.has(p.replace(/-/g, '_')))) {
        django = true
    }
    return { reached, django }
}

const [base, head, changedFile] = process.argv.slice(1)
process.stdout.write(JSON.stringify(answer(base, head, JSON.parse(fs.readFileSync(changedFile, 'utf-8')))))
"""


@dataclass(frozen=True)
class Mutation:
    """One change to the tree.

    `to` depends on the kind. For `rename` it is the new path. For `add_import`, `drop_import` and a Python `add`
    it is the module imported. For `modify` it names a content change in a file that is read for its content: a
    schema.json definition change (`change:<name>`, `add:<name>` or `rename:<name>`), a quarantine entry change
    (`add:<mode>:<selector>` or `remove:<id>`), a line to append (`append:<line>`), or the new text of a
    max_migration.txt. A `modify` without it appends a newline.
    """

    kind: str
    path: str
    to: str = ""

    def as_json(self) -> dict[str, str]:
        data = {"kind": self.kind, "path": self.path}
        if self.to:
            data["to"] = self.to
        return data

    @classmethod
    def from_json(cls, data: dict[str, str]) -> "Mutation":
        return cls(data["kind"], data["path"], data.get("to", ""))

    def changes_graph(self) -> bool:
        if self.kind not in GRAPH_CHANGING:
            return False
        return self.kind == "delete_unit" or self.path.endswith(".py") or self.to.endswith(".py")


class ScratchTree(Checkout):
    """A detached worktree at the base commit. Each case mutates it, commits, and checks the base out again."""

    def __init__(self, workdir: Path, base: str, repo_root: Path = REPO_ROOT, upstream_url: str = UPSTREAM_URL) -> None:
        super().__init__(workdir, repo_root, upstream_url)
        self.base = base

    def ensure(self) -> None:
        if not self.path.exists():
            self._add_worktree(self.base)
        # Another checkout at this path would take the reset and clean below.
        self._refuse_foreign_worktree()
        # turbo-discover.js prefers ./node_modules/.bin/turbo over the caching shim on PATH. An earlier `git worktree
        # add` with hooks on could have installed one, so it goes before every simulation.
        shutil.rmtree(self.path / "node_modules", ignore_errors=True)
        self.restore(None)

    def restore(self, head: str | None) -> None:
        """Moves HEAD, the index and the files back to the base with plumbing, since `git checkout` would run the
        repo's post-checkout hook, which installs node_modules into the tree. From a committed head only the files
        that differ change. Without one, the whole tree is reset and stray files under products/ go."""
        if head is None:
            run([*GIT, "read-tree", "-u", "--reset", self.base], cwd=self.path)
            run([*GIT, "clean", "--quiet", "-fd", "--", "products"], cwd=self.path)
        else:
            run([*GIT, "read-tree", "-m", "-u", head, self.base], cwd=self.path)
        run([*GIT, "update-ref", "--no-deref", "HEAD", self.base], cwd=self.path)

    def tracked(self) -> list[str]:
        """Tracked files, without symlinks. A modify writes through a file symlink to its target, so the link
        itself never shows in the diff, and a directory symlink cannot be written at all."""
        files: list[str] = []
        for entry in run_z(["git", "ls-files", "-s", "-z"], cwd=self.path):
            info, path = entry.split("\t", 1)
            if info.split(" ", 1)[0] != "120000":
                files.append(path)
        return files

    def apply(self, mutations: list[Mutation]) -> str:
        """Writes the mutations, commits them on top of the base and checks the commit out. Returns its SHA."""
        touched: list[str] = []
        for mutation in mutations:
            touched.extend(self._apply(mutation))
        # --force: some tracked files sit under ignored directories, such as frontend/__snapshots__, and a plain add
        # refuses to name them.
        run(["git", "add", "--all", "--force", "--", *sorted(set(touched))], cwd=self.path)
        tree = run(["git", "write-tree"], cwd=self.path).strip()
        command = ["git", "commit-tree", "--no-gpg-sign", "-p", self.base, "-m", "postmono simulation", tree]
        env = {**os.environ, **COMMIT_IDENTITY}
        head = run(command, cwd=self.path, env=env).strip()
        run(["git", "update-ref", "--no-deref", "HEAD", head], cwd=self.path)
        return head

    def _modify(self, target: Path, mutation: Mutation) -> None:
        if not mutation.to:
            with target.open("a") as opened:
                opened.write("\n")
            return
        if mutation.to.startswith("append:"):
            with target.open("a") as opened:
                opened.write(f"\n{mutation.to.removeprefix('append:')}\n")
            return
        if mutation.path == SCHEMA_JSON:
            self._change_schema(target, mutation.to)
            return
        if mutation.path == QUARANTINE_FILE:
            self._change_quarantine(target, mutation.to)
            return
        if target.name == "max_migration.txt":
            target.write_text(f"{mutation.to}\n")
            return
        raise ValueError(f"no content change {mutation.to!r} for {mutation.path}")

    def _change_schema(self, target: Path, change: str) -> None:
        """Changes one definition, which is what schema-impact.js compares between base and head."""
        schema = json.loads(target.read_text())
        definitions = schema["definitions"]
        action, _, name = change.partition(":")
        if action == "change":
            definitions[name] = {**definitions[name], "description": "Changed by the postmono simulation."}
        elif action == "add":
            definitions[name] = {"type": "object", "additionalProperties": False}
        elif action == "rename":
            definitions[f"{name}Renamed"] = definitions.pop(name)
        else:
            raise ValueError(f"unknown schema change {change!r}")
        target.write_text(json.dumps(schema, indent=4, ensure_ascii=False) + "\n")

    def _change_quarantine(self, target: Path, change: str) -> None:
        quarantine = json.loads(target.read_text())
        action, _, rest = change.partition(":")
        if action == "remove":
            quarantine["entries"] = [entry for entry in quarantine["entries"] if entry.get("id") != rest]
        elif action == "add":
            mode, _, selector = rest.partition(":")
            entry = {
                "id": selector,
                "runner": "pytest",
                "reason": "Added by the postmono simulation",
                "owner": "@team-devex",
                "issue": "https://github.com/PostHog/posthog/issues/1",
                "added": TODAY,
                "expires": QUARANTINE_EXPIRES,
                "mode": mode,
            }
            quarantine["entries"] = sorted([*quarantine["entries"], entry], key=lambda item: item["id"])
        else:
            raise ValueError(f"unknown quarantine change {change!r}")
        target.write_text(json.dumps(quarantine, indent=4) + "\n")

    def _drop_import(self, target: Path, module: str) -> None:
        lines = target.read_text().splitlines(keepends=True)
        dropped = [index for index, line in enumerate(lines) if imported_module(line) == module]
        if not dropped:
            raise ValueError(f"{target.name} has no single-line import of {module}")
        for index in dropped:
            lines[index] = "\n"
        target.write_text("".join(lines))

    def _apply(self, mutation: Mutation) -> list[str]:
        target = self.path / mutation.path
        if target.is_symlink():
            raise ValueError(f"{mutation.path} is a symlink, so a change to it would not show in the diff")
        if mutation.kind == "modify":
            self._modify(target, mutation)
            return [mutation.path]
        if mutation.kind == "add":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(self._new_content(mutation))
            return [mutation.path]
        if mutation.kind == "delete":
            target.unlink()
            return [mutation.path]
        if mutation.kind == "delete_unit":
            shutil.rmtree(target)
            return [mutation.path]
        if mutation.kind == "rename":
            destination = self.path / mutation.to
            destination.parent.mkdir(parents=True, exist_ok=True)
            target.rename(destination)
            return [mutation.path, mutation.to]
        if mutation.kind == "add_import":
            with target.open("a") as opened:
                opened.write(f"\nimport {mutation.to}  # noqa\n")
            return [mutation.path]
        if mutation.kind == "drop_import":
            self._drop_import(target, mutation.to)
            return [mutation.path]
        raise ValueError(f"unknown mutation kind {mutation.kind!r}")

    def _new_content(self, mutation: Mutation) -> str:
        path = mutation.path
        if path.endswith(".json"):
            return "{}\n"
        if path.endswith(".md"):
            return "# Added by the simulation\n"
        if path.endswith(".py") and mutation.to:
            return f"import {mutation.to}  # noqa\n"
        return "\n"


class HoglintAnswers:
    """Hoglint's answer (format 2: watched sets, closures and product graph) and its file-level import map, which the
    selector scenarios read for importers: the base tree's, kept, and a head tree's, run fresh."""

    def __init__(self, workdir: Path, base: str) -> None:
        self.base_dir = workdir / f"hoglint-base-{base[:12]}"
        self.head_dir = workdir / "hoglint-head"

    def _run(self, tree: Path, directory: Path) -> None:
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
        env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
        command = ["uv", "run", "--no-project", ".github/scripts/hoglint_run.py", "watched", "--level", "isolated"]
        command += ["--out", str(directory / "watched.json"), "--map", str(directory / "map.json")]
        run(command, cwd=tree, env=env)

    def base(self, tree: Path) -> Path:
        if not (self.base_dir / "map.json").exists():
            self._run(tree, self.base_dir)
        return self.base_dir

    def head(self, tree: Path) -> Path:
        self._run(tree, self.head_dir)
        return self.head_dir


class PathsFilters:
    """The `changes` job's filter results for a diff."""

    def __init__(self, tree: Path, node_path: str) -> None:
        self.tree = tree
        self.node_path = node_path
        self.cache: dict[tuple[str, ...], dict[str, bool]] = {}

    def evaluate(self, diff: list[str], scratch: Path) -> dict[str, bool]:
        key = tuple(diff)
        if key not in self.cache:
            self.cache = {key: self._evaluate(diff, scratch)}
        return self.cache[key]

    def _evaluate(self, diff: list[str], scratch: Path) -> dict[str, bool]:
        changes = []
        for line in diff:
            status, file = line.split("\t", 1)
            changes.append({"filename": file, "status": GIT_STATUS_NAMES.get(status[0], "modified")})
        changes_file = scratch / "changes.json"
        changes_file.write_text(json.dumps(changes))
        env = {**os.environ, "NODE_PATH": self.node_path}
        output = run(["node", "-e", FILTERS_SCRIPT, str(self.tree / WORKFLOW), str(changes_file)], env=env)
        return json.loads(output)


def node_libraries() -> str:
    """The pnpm store directories that hold js-yaml 4 and picomatch 4, the versions the paths-filter action uses."""
    store = REPO_ROOT / "node_modules" / ".pnpm"
    directories = []
    for name in ("js-yaml@4.", "picomatch@4."):
        found = sorted(store.glob(f"{name}*"))
        if not found:
            raise RuntimeError(f"no {name}* package in {store}; run pnpm install in the repo")
        directories.append(str(found[-1] / "node_modules"))
    return os.pathsep.join(directories)


@dataclass(frozen=True)
class StageRun:
    """The workflow inputs of one stage: the event, the PR's state and the history read."""

    stage: str
    full_pass: bool
    event: str = "pull_request"
    draft: bool = False
    head_ref: str = "feat/simulated"
    labels: tuple[str, ...] = ()
    kill_switch: bool = False
    rearmed: bool = False

    @classmethod
    def of(cls, stage: str, full_pass: bool) -> "StageRun":
        """Mirrors the stage resolution in end-state §5. Only ready reads the full-pass history."""
        if stage == "draft":
            return cls(stage, full_pass, draft=True)
        if stage == "ready":
            return cls(stage, full_pass)
        if stage == "recovery":
            return cls(stage, full_pass, rearmed=True)
        if stage == "unnarrowed":
            return cls(stage, full_pass, kill_switch=True)
        if stage == "queue":
            return cls(stage, full_pass, draft=True, head_ref=QUEUE_HEAD)
        if stage == "forced":
            return cls(stage, full_pass, labels=(FORCE_LABEL,))
        if stage == "master":
            return cls(stage, full_pass, event="schedule", head_ref="")
        raise ValueError(f"no workflow inputs for stage {stage!r}")

    def is_pull_request(self) -> bool:
        return self.event == "pull_request"

    def is_queue(self) -> bool:
        return self.head_ref.startswith("trunk-merge/")

    def forced(self) -> bool:
        return FORCE_LABEL in self.labels

    def history_read(self) -> bool:
        """Whether the full-run lookup step runs, so FULL_RUN_ALREADY_PASSED can be true."""
        return self.is_pull_request() and not self.is_queue() and not self.forced() and not self.draft


@dataclass(frozen=True)
class ChangedFilters:
    backend: bool
    legacy: bool
    schema: bool

    @classmethod
    def of(cls, run_inputs: StageRun, filters: dict[str, bool]) -> "ChangedFilters":
        """The `changes` job outputs. A non-PR event skips the filter step, so every output defaults to true."""
        if not run_inputs.is_pull_request():
            return cls(True, True, True)
        forced = run_inputs.forced()
        runtime = (
            filters["product_skills_read_at_runtime"]
            or filters["product_prompts_read_at_runtime"]
            or filters["core_markdown_read_at_runtime"]
        )
        return cls(
            backend=forced or filters["backend"] or runtime,
            legacy=forced or filters["legacy"] or filters["core_markdown_read_at_runtime"],
            schema=filters["schema"],
        )


class WorkflowGuards:
    """The jobs ci-backend.yml starts for a discover result: the turbo-tests and build_django_matrix conditions."""

    def __init__(self, run_inputs: StageRun, changed: ChangedFilters, compat_versions: bool) -> None:
        self.run_inputs = run_inputs
        self.changed = changed
        self.compat_versions = compat_versions

    def units(self, result: dict[str, Any], package_dirs: dict[str, str]) -> list[str]:
        inputs = self.run_inputs
        if inputs.draft and not inputs.is_queue() and not inputs.forced():
            return []
        products: set[str] = set()
        for entry in result["matrix"]:
            for leg in entry.get("legs", [entry]):
                for token in leg.get("filters", "").split():
                    if token.startswith("--filter=@posthog/products-"):
                        products.add(token.removeprefix("--filter=@posthog/products-"))
        return sorted(package_dirs.get(product, product.replace("-", "_")) for product in products)

    def django(self, result: dict[str, Any]) -> dict[str, Any]:
        selection = result["selection"]
        mode = selection.get("mode") or ""
        inputs = self.run_inputs
        is_draft = inputs.draft and not inputs.is_queue()
        if not mode and is_draft and not inputs.forced():
            mode = "skip"
        if mode == "skip":
            return {}
        if not (self.changed.legacy or result["run_legacy"] is not False):
            return {}
        legacy_mode_leg = not inputs.is_pull_request()
        if mode == "selected":
            variants: dict[str, Any] = {}
            for variant, key in DJANGO_VARIANT_FILES.items():
                files = sorted(selection.get(key, "").split())
                if not files:
                    continue
                if variant == "poe" and not (legacy_mode_leg and selection.get("run_poe")):
                    continue
                if variant == "compat" and not self.compat_versions:
                    continue
                variants[variant] = files
            return variants
        variants = {"core": "full", "temporal": "full"}
        if legacy_mode_leg:
            variants["poe"] = "full"
        if self.compat_versions:
            variants["compat"] = "full"
        return variants

    def old_side(self, result: dict[str, Any] | None, package_dirs: dict[str, str]) -> dict[str, Any]:
        if result is None:
            return {"units": []}
        old: dict[str, Any] = {"units": self.units(result, package_dirs)}
        django = self.django(result)
        if django:
            old["suites"] = {"django": django}
        return old


class SelectorRules:
    """The real selector's rules for the tests a diff names by path and the Django segment that runs each test,
    loaded from the scratch tree's copy of tools/snob_backend_test_selection_shadow.py. That module resolves files
    against its own REPO_ROOT, so it reads the tree as the diff leaves it, with added tests present and deleted
    ones gone."""

    MODULE = "tools/snob_backend_test_selection_shadow.py"
    BROAD_GROUPS = ("temporal", "clickhouse")

    def __init__(self, tree: Path) -> None:
        # run_path, not an import: Hoglint reads a write to sys.modules as a rebinding of every module, and the
        # selector's dataclasses still find their module, which run_path registers while the file runs.
        self.module = SimpleNamespace(**runpy.run_path(str(tree / self.MODULE), run_name="postmono_sim_selector"))
        self.tree = tree

    def is_test(self, path: str) -> bool:
        return self.module._is_test_file(path)

    def product(self, path: str) -> str | None:
        return self.module._product_name(path)

    def _tests_in(self, directory: str) -> set[str]:
        return {
            str(file.relative_to(self.tree))
            for file in (self.tree / directory).glob("*.py")
            if self.is_test(str(file.relative_to(self.tree)))
        }

    def named_tests(self, changed: list[str]) -> list[str]:
        """Changed test files, and the test that owns each changed snapshot, as the selector's changed_tests and
        snapshot_owners groups give them."""
        tests = {path for path in changed if self.is_test(path)}
        for path in changed:
            tests.update(self._snapshot_owners(path))
        return self.module._runnable_test_files(tests)

    def broad_tests(self, changed: list[str]) -> list[str]:
        """The tests of ast_select_tests' Temporal and ClickHouse groups: every test that uses Temporal when a changed
        path names temporal, and every test that uses ClickHouse when one names clickhouse, Python or not. Only a test
        whose path or text names the word can use it, so only those are classified."""
        changed = [path for path in changed if not path.startswith(self.module.REPO_CHECKS_ONLY_PATHS)]
        words = [word for word in self.BROAD_GROUPS if any(word in path for path in changed)]
        if not words:
            return []
        tests: set[str] = set()
        for path in self.module._iter_python_files():
            if not self.is_test(path):
                continue
            text = f"{path}\n{(self.tree / path).read_text(errors='replace')}".lower()
            if not any(word in text for word in words):
                continue
            features = self.module.classify_test_file(path)
            if ("temporal" in words and features.uses_temporal) or ("clickhouse" in words and features.uses_clickhouse):
                tests.add(path)
        return self.module._runnable_test_files(tests)

    def segments(self, tests: list[str]) -> dict[str, list[str]]:
        return self.module.selected_files_by_segment(tests)

    def full_run_reasons(self, changed: list[str], base: str | None) -> list[str]:
        """The full-run reasons that ast_select_tests gives the diff, with its per-file rules, its high-fanout list
        and its changed-file limit. The settings rule compares against `base` with git in the tree."""
        module = self.module
        changed = [path for path in changed if not path.startswith(module.REPO_CHECKS_ONLY_PATHS)]
        high_fanout = module._load_high_fanout_files()
        reasons: list[str] = []
        for path in changed:
            if self.is_test(path) or self._snapshot_owners(path):
                continue
            reason = module._full_run_reason(path, base, changed)
            if reason:
                reasons.append(reason)
            if path in high_fanout:
                reasons.append(f"{path} is a high-fanout file (testmon: >50% of tests)")
        changed_code = [path for path in changed if not self.is_test(path) and path.endswith(".py")]
        if len(changed_code) > module.MAX_CHANGED_FILES:
            reasons.append(f"too many changed files ({len(changed_code)} > {module.MAX_CHANGED_FILES})")
        return sorted(reasons)

    def _snapshot_owners(self, path: str) -> list[str]:
        if not path.endswith(".ambr"):
            return []
        return self.module._snapshot_owner_tests(path, self._tests_in(str(PurePosixPath(path).parent.parent)))


@dataclass(frozen=True)
class SelectorScenario:
    """What the backend test selector answered, written as its artifact. `absent` means the step failed.
    `ok_importers` is `ok` with the products of the files that import a changed file, which Snob's import graph
    reaches through their tests."""

    name: str

    # `ok_importers` takes its weight from `ok` and sits right after it, so every diff that drew another name before
    # draws the same name now.
    NAMES = ("ok", "ok_importers", "absent", "full_run", "snob_failed", "no_durations", "empty")

    @classmethod
    def pick(cls, rng: random.Random) -> "SelectorScenario":
        return cls(rng.choices(cls.NAMES, weights=(45, 10, 10, 10, 10, 5, 10))[0])

    def selection(
        self, changed: list[str], rules: SelectorRules, base: str | None, importers: dict[str, list[str]]
    ) -> dict[str, Any] | None:
        """`importers` maps a file to the files that import it, as Hoglint's import map at the head gives it."""
        if self.name == "absent":
            return None
        python = [file for file in changed if file.endswith(".py")]
        named = rules.named_tests(changed)
        core_code = [file for file in python if not file.startswith("products/") and not rules.is_test(file)]
        tests = sorted({*named, *rules.broad_tests(changed), *(["posthog/api/test/test_team.py"] if core_code else [])})
        reached = []
        if self.name == "ok_importers":
            reached = [importer for file in changed for importer in importers.get(file, [])]
        products = sorted({rules.product(file) for file in [*python, *tests, *reached]} - {None})
        if self.name == "empty":
            tests, products = [], []
        # The rules' own reasons come with every answer, as the real selector gives them whatever else it found.
        full_run_reasons = rules.full_run_reasons(changed, base)
        if self.name == "full_run":
            full_run_reasons.append("simulated full-run request")
        return {
            "changed_files": changed,
            "changed_file_count": len(changed),
            "snob": {"status": "failed" if self.name == "snob_failed" else "ok"},
            "ast": {"full_run_reasons": full_run_reasons},
            "durations": {"total_seconds": 0 if self.name == "no_durations" else 1000},
            "combined": {
                "segments": rules.segments(tests),
                "products": products,
                "tests": tests,
                "count": len(tests),
            },
        }


@dataclass
class OldRun:
    old: dict[str, Any]
    skips: dict[str, str] = field(default_factory=dict)


class OldSelector:
    """Runs turbo-discover.js from the scratch tree with a stage's environment."""

    def __init__(self, workdir: Path, tree: Path) -> None:
        self.workdir = workdir
        self.tree = tree
        self.shims = workdir / "shims"
        self.turbo_cache = workdir / "turbo-cache"
        self.filters = PathsFilters(tree, node_libraries())

    def prepare(self) -> None:
        self.shims.mkdir(parents=True, exist_ok=True)
        self.turbo_cache.mkdir(parents=True, exist_ok=True)
        for name, text in (("turbo", TURBO_SHIM.format(turbo=TURBO)), ("uv", UV_SHIM)):
            shim = self.shims / name
            shim.write_text(text)
            shim.chmod(0o755)
        (self.workdir / "fixed-date.js").write_text(FIXED_DATE)

    def _env(
        self, inputs: StageRun, changed: ChangedFilters, base: str, head: str, selection: Path | None, hoglint: Path
    ) -> dict[str, str]:
        selection_applies = (
            inputs.is_pull_request() and not inputs.is_queue() and not inputs.forced() and changed.backend
        )
        selector_ran = selection_applies and (changed.legacy or not inputs.draft) and not inputs.kill_switch
        event_file = self.workdir / "event.json"
        event = {"pull_request": {"number": 1, "draft": inputs.draft}} if inputs.is_pull_request() else {}
        event_file.write_text(json.dumps(event))
        pull_request = inputs.is_pull_request()
        env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
        env.update(
            {
                "PATH": f"{self.shims}:{env['PATH']}",
                "POSTMONO_SIM_TURBO_CACHE": str(self.turbo_cache),
                "POSTMONO_SIM_HOGLINT": str(hoglint),
                "RECORD_NOW": "2026-12-01T12:00:00Z",
                "GITHUB_EVENT_NAME": inputs.event,
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_HEAD_REF": inputs.head_ref if pull_request else "",
                "GITHUB_REF_NAME": inputs.head_ref or "master",
                "GITHUB_SHA": head,
                "GITHUB_RUN_ID": "",
                "SELECTION_APPLIES": str(selection_applies).lower(),
                "TURBO_SCM_BASE": base if pull_request else "",
                "TURBO_SCM_HEAD": head if pull_request else "",
                "LEGACY_CHANGED": str(changed.legacy).lower(),
                "SCHEMA_CHANGED": str(changed.schema).lower(),
                "SELECTION_JSON": str(selection) if selector_ran and selection is not None else "",
                "SELECTION_DISABLED": str(inputs.kill_switch).lower(),
                "PR_DRAFT": str(inputs.draft).lower() if pull_request else "",
                "FULL_RUN_ALREADY_PASSED": str(inputs.full_pass and inputs.history_read()).lower(),
                "QUEUE_KICK_REARMED": str(inputs.rearmed).lower(),
                # The lookup step runs where the full-run lookup does, and it succeeds in every simulated run.
                "QUEUE_KICK_STATE_READ": str(inputs.history_read() and not inputs.kill_switch).lower(),
                "QUEUE_GATED_CASCADES_DISABLED": "false",
                "RUN_NEW_EVENTS_SCHEMA": "false",
                "SKIP_PRODUCT_TESTS": "",
            }
        )
        return env

    def run(
        self,
        inputs: StageRun,
        diff: list[str],
        base: str,
        head: str,
        selection: Path | None,
        hoglint: Path,
        package_dirs: dict[str, str],
    ) -> OldRun:
        changed = ChangedFilters.of(inputs, self.filters.evaluate(diff, self.workdir))
        guards = WorkflowGuards(inputs, changed, self._compat_versions())
        if not changed.backend:
            return OldRun(guards.old_side(None, package_dirs))
        env = self._env(inputs, changed, base, head, selection, hoglint)
        command = ["node", "-r", str(self.workdir / "fixed-date.js"), ".github/scripts/turbo-discover.js"]
        completed = subprocess.run(command, cwd=self.tree, env=env, capture_output=True, text=True)
        if completed.returncode != 0:
            raise RuntimeError(f"turbo-discover.js failed at {inputs.stage}: {completed.stderr.strip()[-800:]}")
        log = DiscoverLog(f"Result: {completed.stdout.strip()}\n{completed.stderr}")
        quarantined = log.dropped("Quarantined products (mode: skip)")
        skips = {package_dirs.get(name, name.replace("-", "_")): "quarantined" for name in quarantined}
        return OldRun(guards.old_side(log.result, package_dirs), skips)

    def _compat_versions(self) -> bool:
        versions = json.loads((self.tree / ".github/clickhouse-versions.json").read_text())
        oldest = versions.get("oldest_supported")
        return any(value != oldest for value in versions.values())


class LibImporters:
    """Writes lib-importers.json, the units a changed lib package reaches, with turbo-discover.js's lib cascade.

    It runs on the scratch tree with OldSelector's shims, so Turbo answers from the same cache and Hoglint's answer is
    the case's own.
    """

    def __init__(self, tree: Path, shims: Path, turbo_cache: Path) -> None:
        self.tree = tree
        self.shims = shims
        self.turbo_cache = turbo_cache

    def evidence(
        self, base: str, head: str, hoglint: Path, changed: list[str], unit_name: Callable[[str], str]
    ) -> dict[str, Any] | None:
        """The reach evidence, or None when no changed file is in a lib package."""
        changed_file = self.shims.parent / "lib-changed.json"
        changed_file.write_text(json.dumps(changed))
        env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
        env.update(
            {
                "PATH": f"{self.shims}:{env['PATH']}",
                "POSTMONO_SIM_TURBO_CACHE": str(self.turbo_cache),
                "POSTMONO_SIM_HOGLINT": str(hoglint),
                "TURBO_SCM_BASE": base,
                "TURBO_SCM_HEAD": head,
            }
        )
        answer = json.loads(run(["node", "-e", LIBS_SCRIPT, base, head, str(changed_file)], cwd=self.tree, env=env))
        if answer is None:
            return None
        if answer["reached"] is None:
            return {"format": 1, "complete": False, "targets": []}
        targets = {unit_name(product) for product in answer["reached"]}
        if answer["django"]:
            targets.add("django")
        return {"format": 1, "complete": True, "targets": sorted(targets)}


class CaseBuilder:
    """Builds a `generated` case: the same tree, diff, facts and evidence for the old selector and PostMono."""

    def __init__(
        self,
        workdir: Path,
        base: str,
        stages: list[str],
        trusted_revisions: list[str],
        repo_root: Path = REPO_ROOT,
        upstream_url: str = UPSTREAM_URL,
    ) -> None:
        self.workdir = workdir
        self.stages = stages
        self.tree = ScratchTree(workdir, base, repo_root, upstream_url)
        # SelectorRules loads the base's selector module into this process, and turbo-discover.js and Hoglint run from
        # the base tree, so the base's code runs as the operator.
        refuse_untrusted_revision(self.tree, base, trusted_revisions)
        self.tree.ensure()
        self.hoglint = HoglintAnswers(workdir, base)
        self.old_selector = OldSelector(workdir, self.tree.path)
        self.old_selector.prepare()
        self.lib_importers = LibImporters(self.tree.path, self.old_selector.shims, self.old_selector.turbo_cache)
        self.selector_rules = SelectorRules(self.tree.path)

    def build(
        self, case_id: str, mutations: list[Mutation], scenario: SelectorScenario, description: str
    ) -> dict[str, Any]:
        base = self.tree.base
        base_answer = self.hoglint.base(self.tree.path)
        head = None
        try:
            head = self.tree.apply(mutations)
            hoglint = self.hoglint.head(self.tree.path) if any(m.changes_graph() for m in mutations) else base_answer
            return self._case(case_id, mutations, scenario, description, base, head, hoglint)
        finally:
            self.tree.restore(head)

    def _case(
        self,
        case_id: str,
        mutations: list[Mutation],
        scenario: SelectorScenario,
        description: str,
        base: str,
        head: str,
        hoglint: Path,
    ) -> dict[str, Any]:
        diff = self.tree.diff(base, head)
        changed = [line.split("\t", 1)[1] for line in diff]
        package_dirs = self.tree.package_dirs()
        evidence_builder = EvidenceBuilder(self.tree, package_dirs)
        links = evidence_builder.links(changed, self.tree.resolve(base))
        evidence: dict[str, Any] = {
            "hoglint-evidence.json": evidence_builder.graph(
                hoglint / "watched.json", hoglint / "map.json", changed, links
            )
        }
        importers = json.loads((hoglint / "map.json").read_text())
        selection = scenario.selection(changed, self.selector_rules, base, importers)
        selection_file = None
        if selection is not None:
            selection_file = self.workdir / "selection.json"
            selection_file.write_text(json.dumps(selection))
            evidence["selection.postmono.json"] = evidence_builder.selector(selection, changed)
        if any(file in SCHEMA_TRIGGERS for file in changed):
            evidence["schema-impact.json"] = evidence_builder.schema_reach(base)
        lib_reach = self.lib_importers.evidence(base, head, hoglint, changed, evidence_builder.unit_name)
        if lib_reach is not None:
            evidence["lib-importers.json"] = lib_reach
        evidence["links.json"] = links

        old: dict[str, Any] = {}
        old_after_full_pass: dict[str, Any] = {}
        skips: dict[str, str] = {}
        by_inputs: dict[StageRun, OldRun] = {}
        for stage in self.stages:
            for full_pass in (False, True):
                inputs = StageRun.of(stage, full_pass)
                key = StageRun.of(stage, full_pass and inputs.history_read())
                if key not in by_inputs:
                    by_inputs[key] = self.old_selector.run(
                        inputs, diff, base, head, selection_file, hoglint, package_dirs
                    )
                result = by_inputs[key]
                skips.update(result.skips)
                (old_after_full_pass if full_pass else old)[stage] = result.old
        return {
            "id": case_id,
            "tier": "generated",
            "description": description,
            "source": {
                "base": base,
                "master": run(["git", "merge-base", base, PUBLIC_MASTER], cwd=REPO_ROOT).strip(),
                "mutations": [mutation.as_json() for mutation in mutations],
                "selector": scenario.name,
                "hoglint": "head" if hoglint == self.hoglint.head_dir else "base",
            },
            "units": self.tree.units(),
            "diff": diff,
            "facts": {"stage": self.stages[0], "full_pass": False, "skips": skips, "stage_source": STAGE_SOURCE},
            "evidence": evidence,
            "old": old,
            "old_after_full_pass": old_after_full_pass,
        }
