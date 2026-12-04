"""Generates diffs, runs PostMono and the old selector on each, and checks PostMono never runs less.

`targeted` makes one single-file case per rule of postmono.toml (each include, exclusion, trigger and input row),
per boundary the old selector draws, and per kind of file in every product: isolated internals, contracts,
non-isolated code, tests, fixtures, test helpers, models, migrations, prompts, skills data, plain Markdown,
frontend code and package manifests. It also adds, deletes and renames Python files across products, and adds
and removes a product.

`mixed` makes seeded multi-file diffs in one of two shapes. `realistic`, the default, follows recent backend PRs on
master: most diffs change one product's code with its tests and snapshots, a few only its tests, some reach into
core or a second product, a share add files or a migration, and sizes run from one file to thirty with a median near
six. Beside a backend product change they carry files of other kinds, such as Markdown, frontend code, workflows or
Rust, at the rates master shows, and every kind at a small floor rate.
`strata` samples a stratum first (a kind of product file, or a kind of file outside products/), then a product,
then a file, so rare kinds weigh as much as common ones; its templates weight product-plus-core changes, import
chains, import cycles, and moves across admission boundaries. In both, a modify changes what matters for the kind
of file: a Python file gains or loses an import of a repo module, schema.json a definition, the quarantine file an
entry. `strata` decides the import change per Python file, `realistic` once per diff, for one of its Python files.
Added Python files import what a sibling imports.

Diff `i` under `--seed s` is always the same diff for the same base commit and the same Hoglint answer, since the
strata, contracts, edges and file contents come from both. Each report line carries the seed, the index, the base
SHA and a digest of the Hoglint answer. A failing diff is written as a permanent case, and then shrunk, one
mutation at a time, to a smaller diff that still shows the same failure: the same missed items, floor rules and
planner error classes. The shrunk case is written next to it and names the original in its source.

Each case is built by oracle.py on a scratch worktree, so both planners see the same tree, diff, facts and
evidence, for every stage and both full-pass values. A case names two commits: `source.base` is the commit the tree
was built from, and `source.master` is its merge-base with origin/master, so a reader can check out where the base
left master. The replay then compares them. A case that misses an old item or breaks the safety floor is written to
--failures as a permanent replay case. Those cases go to postmono/oracle/ in the corpus checkout ($CORPUS), not
to this repo. Every extra item is listed with the obligation that made PostMono run it.

The scratch worktree is no sandbox. The simulator loads the base's selector module into its own process and runs the
base's turbo-discover.js and Hoglint as the operator, so it builds cases only from a reviewed base: a commit on the
first-parent line of PostHog/posthog's master, as record.py checks. A base with the PostMono tooling on top is not
on that line, so read its diff against master and pass --trust-revision with its full SHA.

Run it with the repo's dependencies installed (node_modules for turbo, js-yaml and picomatch) and uv on PATH. The
policy is the model built from postmono.toml, since the generator enumerates every derived glob:

    uv run --no-project tools/postmono-posthog/run.py model --root . --out ~/.cache/postmono-sim/model.json
    uv run --locked --only-group postmono python tools/postmono-replay/simulate.py targeted \
        --model ~/.cache/postmono-sim/model.json \
        --workdir ~/.cache/postmono-sim --sample 20 --failures $CORPUS/postmono/oracle
    uv run --locked --only-group postmono python tools/postmono-replay/simulate.py mixed \
        --model ~/.cache/postmono-sim/model.json \
        --workdir ~/.cache/postmono-sim --seed 1 --budget 200 --failures $CORPUS/postmono/oracle

Shards (`--shard k/n`) need a --workdir each, since each holds its own scratch worktree (about 1.5 GB). The full
gate run, on a machine with cores to spare such as a devbox, from the repo root:

    mkdir -p ~/.cache/postmono-sim
    for k in $(seq 0 15); do
      w=~/.cache/postmono-sim/$k
      uv run --locked --only-group postmono python tools/postmono-replay/simulate.py mixed \\
        --model ~/.cache/postmono-sim/model.json \\
        --seed 1 --budget 10000 --shard $k/16 --workdir $w --report $w.jsonl \\
        --failures $CORPUS/postmono/oracle > $w.out 2>&1 &
    done; wait

The targeted set runs the same way with `targeted` and no --seed or --budget.
"""

import sys
import json
import time
import random
import hashlib
import argparse
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from case_paths import replace_file
from oracle import (
    QUARANTINE_FILE,
    REPO_ROOT,
    SCHEMA_JSON,
    CaseBuilder,
    Mutation,
    SelectorRules,
    SelectorScenario,
    imported_module,
)
from record import GRAPH_SCRIPT, REPO, full_sha, run
from replay import DEFAULT_CANDIDATE, Candidate, Case, Replay, load_policy

SIM_NAME = "postmono_sim_added"
REPO_PACKAGES = ("products.", "posthog.", "ee.", "common.")
PRODUCT_PACKAGE_PREFIX = "@posthog/products-"

# Paths where the old selector or the paths filters draw a line that postmono.toml does not spell out as a glob.
# Each gets one case, whichever side of the line its first tracked file falls on.
BOUNDARIES = (
    "ee/frontend/**",
    "products/desktop/**",
    "products/warehouse_sources/sources/**",
    "products/*/frontend/**/*.md",
    "posthog/test/repo_invariants/**",
    "posthog/temporal/workflow_catalog.json",
    "posthog/schema.py",
    "posthog/schema_enums.py",
    "posthog/dags/**/*.py",
    "posthog/templates/llms_txt.md",
    "posthog/settings/*.py",
    "posthog/models/**/models.py",
    "posthog/migrations/*.py",
    "posthog/api/__init__.py",
    "posthog/urls.py",
    "posthog/utils.py",
    "posthog/**/README.md",
    "ee/**/*.py",
    "common/hogvm/**/*.py",
    "packages/owners-yaml/**/*.py",
    "rust/hogql/parser/**",
    "products/__init__.py",
    "products/conftest.py",
    "products/db_routing.yaml",
    "products/README.md",
    "products/isolation_baseline.txt",
    "products/*/owners.yaml",
    "products/*/product.yaml",
    "products/*/manifest.tsx",
    "products/*/mcp/tools.yaml",
    "products/replay_vision/skills/exploring-replay-vision-observations/**",
    ".github/scripts/turbo-discover.js",
    ".github/scripts/trunk-impacted-targets.js",
    ".github/workflows/*.yml",
    ".depot/workflows/ci-backend.yml",
    ".depot/workflows/ci-frontend.yml",
    ".depot/actions/**",
    ".test_quarantine.json",
    "frontend/src/scenes/**/*.tsx",
    "frontend/src/queries/schema.json",
    "nodejs/src/**/*.ts",
    "docs/**/*.md",
    "README.md",
)


@dataclass(frozen=True)
class DiffSpec:
    """One diff to build. A generated diff carries the `--seed` and the diff index that rebuild it, and the template
    that shaped it."""

    id: str
    mutations: tuple[Mutation, ...]
    scenario: str = "ok"
    description: str = ""
    seed: int | None = None
    index: int | None = None
    template: str = ""

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mutations": [mutation.as_json() for mutation in self.mutations],
            "scenario": self.scenario,
            "description": self.description,
            "seed": self.seed,
            "index": self.index,
            "template": self.template,
        }

    def with_mutations(self, mutations: list[Mutation]) -> "DiffSpec":
        return DiffSpec(
            self.id, tuple(mutations), self.scenario, self.description, self.seed, self.index, self.template
        )


class BaseTree:
    """The base tree's tracked files and Hoglint's closed answer for it: which products are isolated, their
    watched files and who imports whom. Generators also read file contents from `root`, to pick real imports,
    schema definitions and quarantine entries."""

    def __init__(
        self, files: list[str], answer: dict[str, Any], root: Path | None = None, hoglint_digest: str = ""
    ) -> None:
        self.root = root
        self.hoglint_digest = hoglint_digest
        self.files = sorted(files)
        self.file_set = set(self.files)
        self.isolated = set(answer["isolated"])
        self.watched = {unit: set(paths) for unit, paths in answer["watched"].items()}
        self.imports = {unit: set(deps) for unit, deps in answer["imports"].items()}
        self.by_unit: dict[str, list[str]] = {}
        for file in self.files:
            parts = file.split("/")
            if parts[0] == "products" and len(parts) > 2:
                self.by_unit.setdefault(parts[1], []).append(file)
        self.units = sorted(self.by_unit)

    @classmethod
    def load(cls, builder: CaseBuilder) -> "BaseTree":
        tree = builder.tree.path
        hoglint = builder.hoglint.base(tree)
        output = run(["node", "-e", GRAPH_SCRIPT, str(hoglint / "watched.json"), str(hoglint / "map.json")], cwd=tree)
        digest = hashlib.sha256()
        for name in ("watched.json", "map.json"):
            digest.update((hoglint / name).read_bytes())
        return cls(builder.tree.tracked(), json.loads(output), tree, f"sha256:{digest.hexdigest()}")

    def matching(self, pattern: str) -> list[str]:
        return [file for file in self.files if PurePosixPath(file).full_match(pattern)]

    def read(self, path: str) -> str:
        """The file's text at the base, or "" without a tree or for a file that is not text."""
        if self.root is None:
            return ""
        try:
            return (self.root / path).read_text()
        except (OSError, UnicodeDecodeError):
            return ""


class ProductFiles:
    """Sorts one product's files into the kinds that cascade differently."""

    TEST_DIRS = {"test", "tests", "__snapshots__"}

    def __init__(self, unit: str, base: BaseTree) -> None:
        self.unit = unit
        self.base = base
        self.files = base.by_unit[unit]

    def _inner(self, file: str) -> list[str]:
        return file.split("/")[2:]

    def _in_test_dir(self, file: str) -> bool:
        return any(part in self.TEST_DIRS for part in self._inner(file)[:-1])

    def _is_test_module(self, file: str) -> bool:
        name = file.rsplit("/", 1)[-1]
        if name.endswith(".ambr"):
            return True
        return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))

    def _is_model(self, file: str) -> bool:
        inner = self._inner(file)
        return file.endswith(".py") and (inner[-1] == "models.py" or "models" in inner[:-1])

    def _is_migration(self, file: str) -> bool:
        return file.endswith(".py") and "migrations" in self._inner(file)[:-1]

    def _is_frontend(self, file: str) -> bool:
        return self._inner(file)[0] == "frontend"

    def _is_code(self, file: str) -> bool:
        return (
            file.endswith(".py")
            and not self._is_frontend(file)
            and not self._in_test_dir(file)
            and not self._is_test_module(file)
            and not self._is_model(file)
            and not self._is_migration(file)
            and "skills" not in self._inner(file)[:1]
        )

    def _checks(self) -> dict[str, Callable[[str], bool]]:
        """The kinds in priority order: a file counts as the first kind it fits."""
        watched = self.base.watched.get(self.unit, set())
        isolated = self.unit in self.base.isolated
        return {
            "isolated_internal": lambda f: isolated and self._is_code(f) and f not in watched,
            "contract": lambda f: isolated and self._is_code(f) and f in watched,
            "non_isolated_code": lambda f: not isolated and self._is_code(f),
            "test_module": lambda f: self._is_test_module(f) and not self._is_frontend(f),
            "test_fixture": lambda f: self._in_test_dir(f) and not f.endswith(".py") and not self._is_test_module(f),
            "test_helper": lambda f: self._in_test_dir(f) and f.endswith(".py") and not self._is_test_module(f),
            "model": self._is_model,
            "migration": self._is_migration,
            "prompt": lambda f: "/prompts/" in f and f.endswith(".md") and not self._is_frontend(f),
            "skills_data": lambda f: self._inner(f)[0] == "skills" and not f.endswith(".py"),
            "skills_python": lambda f: self._inner(f)[0] == "skills" and f.endswith(".py"),
            "plain_markdown": lambda f: f.endswith(".md") and "/prompts/" not in f and self._inner(f)[0] != "skills",
            "frontend": lambda f: self._is_frontend(f) and not f.endswith(".md"),
            "package_manifest": lambda f: self._inner(f) in (["package.json"], ["turbo.json"]),
        }

    def by_kind(self) -> dict[str, list[str]]:
        checks = self._checks()
        grouped: dict[str, list[str]] = {}
        for file in self.files:
            kind = next((kind for kind, check in checks.items() if check(file)), "other")
            grouped.setdefault(kind, []).append(file)
        return grouped

    def kinds(self) -> dict[str, str]:
        """The first file of each kind, in path order."""
        picked: dict[str, str] = {}
        for kind, check in self._checks().items():
            found = next((file for file in self.files if check(file)), None)
            if found is not None:
                picked[kind] = found
        return picked

    def code_file(self) -> str | None:
        """A code module, preferring one other than a package's `__init__.py`."""
        code = [file for file in self.files if self._is_code(file)]
        modules = [file for file in code if not file.endswith("/__init__.py")]
        return (modules or code or [None])[0]

    def new_contract_path(self) -> str:
        facade = f"products/{self.unit}/backend/facade"
        if any(file.startswith(f"{facade}/") for file in self.files):
            return f"{facade}/{SIM_NAME}.py"
        return f"products/{self.unit}/backend/{SIM_NAME}.py"


@dataclass(frozen=True, kw_only=True, slots=True)
class PolicyGlob:
    """A glob postmono.toml names, and the section it sits in."""

    where: str
    pattern: str


class TargetedCases:
    """One mutation per case, covering every policy rule, boundary and product file kind."""

    def __init__(self, base: BaseTree, config_path: Path) -> None:
        self.base = base
        self.config = load_policy(config_path)

    def policy_globs(self) -> list[PolicyGlob]:
        """Every glob postmono.toml names, with where it sits. A `!` glob gives a case on its excluded side."""
        config = self.config
        sections: list[tuple[str, list[str]]] = [
            ("admit.paths", config["admit"]["paths"]),
            ("admit.start_only", config["admit"].get("start_only", [])),
            ("admit.runtime", config["admit"].get("runtime", [])),
            ("units.tests", config["units"].get("tests", [])),
            ("units.models", config["units"].get("models", [])),
            ("units.data", config["units"].get("data", [])),
            ("shared", config.get("shared", {}).get("paths", [])),
            ("run_all", config.get("run_all", {}).get("paths", [])),
        ]
        for suite_id, suite in config.get("suites", {}).items():
            sections.append((f"suites.{suite_id}.empty_ok", suite.get("empty_ok", [])))
            sections.append((f"suites.{suite_id}.empty_ok_beside", suite.get("empty_ok_beside", [])))
        for row in config.get("inputs", []):
            sections.append(("inputs", [row["path"]]))
        for name, source in config.get("evidence", {}).items():
            sections.append((f"evidence.{name}.triggers", source.get("triggers", [])))
        return [PolicyGlob(where=where, pattern=pattern) for where, patterns in sections for pattern in patterns]

    def specs(self) -> list[DiffSpec]:
        specs: list[DiffSpec] = []
        seen: set[tuple[str, str]] = set()

        def modify(spec_id: str, file: str, description: str) -> None:
            if ("modify", file) in seen:
                return
            seen.add(("modify", file))
            specs.append(DiffSpec(spec_id, (Mutation("modify", file),), description=description))

        for glob in self.policy_globs():
            matches = self.base.matching(glob.pattern.removeprefix("!"))
            if matches:
                modify(f"rule-{glob.where}-{glob.pattern}", matches[0], f"{glob.where} glob {glob.pattern}")
        for pattern in BOUNDARIES:
            matches = self.base.matching(pattern)
            if matches:
                modify(f"boundary-{pattern}", matches[0], f"boundary {pattern}")
        for unit in self.base.units:
            files = ProductFiles(unit, self.base)
            for kind, file in files.kinds().items():
                modify(f"unit-{unit}-{kind}", file, f"{kind} of {unit}")
        specs.extend(self._structural())
        return [DiffSpec(self._safe(spec.id), spec.mutations, spec.scenario, spec.description) for spec in specs]

    def _structural(self) -> list[DiffSpec]:
        """Adds, deletes and cross-product renames, which need a fresh Hoglint run each."""
        specs: list[DiffSpec] = []
        units = self.base.units
        for index, unit in enumerate(units):
            files = ProductFiles(unit, self.base)
            new_contract = files.new_contract_path()
            specs.append(
                DiffSpec(f"add-{unit}", (Mutation("add", new_contract),), description=f"new file {new_contract}")
            )
            code = files.code_file()
            if code is None:
                continue
            specs.append(DiffSpec(f"delete-{unit}", (Mutation("delete", code),), description=f"deleted {code}"))
            other = units[(index + 1) % len(units)]
            moved = f"products/{other}/backend/{code.rsplit('/', 1)[-1]}"
            if moved not in self.base.files:
                specs.append(
                    DiffSpec(
                        f"rename-{unit}-{other}",
                        (Mutation("rename", code, moved),),
                        description=f"moved {code} to {other}",
                    )
                )
        smallest = min(units, key=lambda unit: len(self.base.by_unit[unit]))
        specs.append(
            DiffSpec(
                f"remove-unit-{smallest}",
                (Mutation("delete_unit", f"products/{smallest}"),),
                description="removed product",
            )
        )
        new_unit = f"products/{SIM_NAME}/backend/__init__.py"
        specs.append(DiffSpec("new-unit", (Mutation("add", new_unit),), description="new product without a package"))
        return specs

    def _safe(self, spec_id: str) -> str:
        return "".join(char if char.isalnum() or char in "-_." else "_" for char in spec_id)[:120]


class FileStrata:
    """Every tracked file in a stratum: a kind of product file, or a kind of file outside products/.

    Sampling picks a stratum first, then a unit for product strata, then a file. So a product with thousands of
    files weighs no more than one with ten, and the frontend tree weighs no more than one workflow file.
    """

    CORE = (
        ("core_settings", ["posthog/settings/**"]),
        ("core_model", ["posthog/models/**/*.py", "ee/models/**/*.py"]),
        ("core_migration", ["posthog/migrations/*.py", "ee/migrations/*.py"]),
        ("core_test", ["posthog/**/test_*.py", "ee/**/test_*.py"]),
        ("core_python", ["posthog/**/*.py", "ee/**/*.py", "common/**/*.py"]),
        ("schema", ["frontend/src/queries/schema.json", "posthog/schema.py", "posthog/schema_enums.py"]),
        ("dependency", ["pyproject.toml", "uv.lock", "requirements*.txt", "package.json", "pnpm-lock.yaml"]),
        ("policy", ["postmono.toml", "hoglint.toml", "tools/hoglint/**", ".test_quarantine.json"]),
        (
            "producer",
            [
                "tools/snob_backend_test_selection_shadow.py",
                ".github/scripts/schema-impact.js",
                ".github/scripts/hoglint_run.py",
                ".github/scripts/backend-full-run-state.js",
                ".github/scripts/turbo-discover.js",
            ],
        ),
        ("workflow", [".github/workflows/**", ".depot/**"]),
        ("lib", ["packages/**"]),
        ("products_root", ["products/*"]),
        ("markdown", ["**/*.md"]),
        ("core_other", ["posthog/**", "ee/**", "common/**"]),
        ("frontend", ["frontend/**"]),
        ("other", ["**"]),
    )

    def __init__(self, base: BaseTree) -> None:
        self.base = base
        self.core: dict[str, list[str]] = {}
        for file in base.files:
            if file.startswith("products/") and file.count("/") > 1:
                continue
            for name, patterns in self.CORE:
                if any(PurePosixPath(file).full_match(pattern) for pattern in patterns):
                    self.core.setdefault(name, []).append(file)
                    break
        self.product: dict[str, dict[str, list[str]]] = {}
        for unit in base.units:
            for kind, files in ProductFiles(unit, base).by_kind().items():
                self.product.setdefault(kind, {})[unit] = files
        self.names = sorted(self.core) + sorted(f"unit:{kind}" for kind in self.product)

    def pick(self, rng: random.Random, stratum: str | None = None) -> str:
        name = stratum if stratum in self.names else rng.choice(self.names)
        if not name.startswith("unit:"):
            return rng.choice(self.core[name])
        by_unit = self.product[name.removeprefix("unit:")]
        return rng.choice(by_unit[rng.choice(sorted(by_unit))])

    def pick_in_unit(self, rng: random.Random, unit: str, kinds: tuple[str, ...]) -> str | None:
        files = [file for kind in kinds for file in self.product.get(kind, {}).get(unit, [])]
        return rng.choice(files) if files else None


def module_of(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def unit_of(path: str) -> str | None:
    parts = path.split("/")
    if parts[0] == "products" and len(parts) > 2:
        return parts[1]
    return None


def parent_of(path: str) -> str:
    return path.rsplit("/", 1)[0]


class ContentChanges:
    """Changes to what a file says, in the way its readers care about: imports of repo modules for Python,
    definitions for schema.json, entries for the quarantine file, and real imports in added files."""

    IMPORT_TARGET_KINDS = ("contract", "non_isolated_code", "isolated_internal", "model")
    SETTINGS_MODULE = "posthog/settings/*.py"
    # The selector requests a full run for a settings change unless it only adds names that nothing else reads. On
    # master, first-parent, over the eight weeks to 2026-12-02, at least 231 of the 369 commits that change a settings
    # module do more than that. A plain modify appends a newline, which the selector reads as no change at all, so
    # this share appends an import, which it reads as a change.
    SETTINGS_FULL_RUN_SHARE = 0.63
    # A cap on the sibling files read for the import of an added file, so a large package costs no more.
    SIBLINGS_READ = 5

    def __init__(self, base: BaseTree, strata: FileStrata, import_share: float) -> None:
        """`import_share` is the share of Python modifies that `change` turns into an import change. The rest only
        touch the file."""
        self.base = base
        self.strata = strata
        self.import_share = import_share
        self.python_by_dir: dict[str, list[str]] = {}
        for file in base.files:
            if file.endswith(".py") and "/" in file:
                self.python_by_dir.setdefault(parent_of(file), []).append(file)
        self._schema_definitions: list[str] | None = None

    def imports(self, path: str, repo_only: bool = True) -> list[str]:
        """The modules the file imports on a single line at column 0."""
        modules = {imported_module(line) for line in self.base.read(path).splitlines()}
        return sorted(m for m in modules if m and (not repo_only or m.startswith(REPO_PACKAGES)))

    def other_product_imports(self, path: str) -> list[str]:
        own = unit_of(path)
        return [m for m in self.imports(path) if m.startswith("products.") and m.split(".")[1] != own]

    def import_target(self, rng: random.Random, source: str) -> str | None:
        """A module of another product, or a core model module, for `source` to import."""
        core_models = self.strata.core.get("core_model", [])
        if core_models and rng.random() < 0.2:
            return module_of(rng.choice(core_models))
        others = [unit for unit in self.base.units if unit != unit_of(source)]
        if not others:
            return None
        target = self.strata.pick_in_unit(rng, rng.choice(others), self.IMPORT_TARGET_KINDS)
        return module_of(target) if target is not None else None

    def import_change(self, rng: random.Random, source: str) -> Mutation:
        """Drops an import of another product when the file has one, else adds one."""
        droppable = self.other_product_imports(source)
        if droppable and rng.random() < 0.5:
            return Mutation("drop_import", source, rng.choice(droppable))
        target = self.import_target(rng, source)
        if target is None:
            return Mutation("modify", source)
        return Mutation("add_import", source, target)

    def schema_definitions(self) -> list[str]:
        if self._schema_definitions is None:
            try:
                schema = json.loads(self.base.read(SCHEMA_JSON) or "{}")
            except json.JSONDecodeError:
                schema = {}
            self._schema_definitions = sorted(schema.get("definitions", {}))
        return self._schema_definitions

    def schema_change(self, rng: random.Random) -> Mutation:
        """Changes, renames or adds a definition. A whitespace edit would change no definition, so schema-impact.js
        would always answer that nothing needs a retest."""
        names = self.schema_definitions()
        if not names:
            return Mutation("modify", SCHEMA_JSON)
        action = rng.choice(["change", "change", "rename", "add"])
        if action == "add":
            return Mutation("modify", SCHEMA_JSON, f"add:PostmonoSimAdded{rng.randrange(1000)}")
        return Mutation("modify", SCHEMA_JSON, f"{action}:{rng.choice(names)}")

    def package_name(self, unit: str) -> str:
        """The dashed product name a quarantine selector uses, from the product's package.json."""
        try:
            name = json.loads(self.base.read(f"products/{unit}/package.json") or "{}").get("name", "")
        except json.JSONDecodeError:
            name = ""
        if name.startswith(PRODUCT_PACKAGE_PREFIX):
            return name.removeprefix(PRODUCT_PACKAGE_PREFIX)
        return unit.replace("_", "-")

    def quarantine_change(self, rng: random.Random) -> Mutation:
        """Removes an entry, or adds one that quarantines a whole product."""
        try:
            entries = json.loads(self.base.read(QUARANTINE_FILE) or "{}").get("entries", [])
        except json.JSONDecodeError:
            entries = []
        ids = sorted(entry["id"] for entry in entries if isinstance(entry.get("id"), str))
        if ids and rng.random() < 0.5:
            return Mutation("modify", QUARANTINE_FILE, f"remove:{rng.choice(ids)}")
        mode = rng.choice(["skip", "skip", "run"])
        return Mutation(
            "modify", QUARANTINE_FILE, f"add:{mode}:product:{self.package_name(rng.choice(self.base.units))}"
        )

    def change(self, rng: random.Random, path: str) -> Mutation:
        """A change to an existing file."""
        if path == SCHEMA_JSON:
            return self.schema_change(rng)
        if path == QUARANTINE_FILE:
            return self.quarantine_change(rng)
        if path.endswith(".py") and rng.random() < self.import_share:
            return self.import_change(rng, path)
        if PurePosixPath(path).full_match(self.SETTINGS_MODULE) and rng.random() < self.SETTINGS_FULL_RUN_SHARE:
            return Mutation("modify", path, "append:import os")
        return Mutation("modify", path)

    def added_file(self, rng: random.Random, directory: str, test: bool = False) -> Mutation:
        """A new Python module that imports what a sibling module imports, so it can add an edge to the graph."""
        siblings = self.python_by_dir.get(directory, [])
        read = rng.sample(siblings, min(self.SIBLINGS_READ, len(siblings)))
        modules = sorted({module for sibling in read for module in self.imports(sibling)})
        if not modules:
            modules = sorted(module_of(sibling) for sibling in siblings)
        name = f"test_{SIM_NAME}_{rng.randrange(1000)}.py" if test else f"{SIM_NAME}_{rng.randrange(1000)}.py"
        return Mutation("add", f"{directory}/{name}", rng.choice(modules) if modules else "")

    def added_migration(self, rng: random.Random, directory: str) -> list[Mutation]:
        """A new migration after the one max_migration.txt names, with max_migration.txt moved to it."""
        latest = self.base.read(f"{directory}/max_migration.txt").strip()
        number = int(latest.split("_", 1)[0]) + 1 if latest[:4].isdigit() else 1
        name = f"{number:04d}_{SIM_NAME}"
        modules = self.imports(f"{directory}/{latest}.py", repo_only=False) if latest else []
        mutations = [Mutation("add", f"{directory}/{name}.py", rng.choice(modules) if modules else "django.db")]
        if latest:
            mutations.append(Mutation("modify", f"{directory}/max_migration.txt", name))
        return mutations


def unique_by_path(mutations: list[Mutation]) -> list[Mutation]:
    """The first mutation of each path, in order."""
    unique: dict[str, Mutation] = {}
    for mutation in mutations:
        unique.setdefault(mutation.path, mutation)
    return list(unique.values())


def companion_kind(path: str) -> str | None:
    """The kind of file a real PR carries beside its backend product change, or None for backend product code and
    for files outside every kind. The first match wins."""
    parts = path.split("/")
    name = parts[-1]
    in_product = parts[0] == "products" and len(parts) > 2
    if in_product and parts[1] in ("mobile", "desktop"):
        return "mobile_desktop"
    if path.startswith("products/warehouse_sources/sources/"):
        return "warehouse_sources"
    if in_product and parts[2] == "skills" and not name.endswith(".py"):
        return "skills_data"
    if "/prompts/" in path and name.endswith(".md"):
        return "prompt"
    if in_product and parts[2] == "frontend":
        return "product_frontend"
    if in_product and name == "owners.yaml":
        return "owners"
    if in_product and "migrations" in parts[2:-1]:
        return "product_migration"
    if parts[0] in ("posthog", "ee") and "migrations" in parts[1:-1]:
        return "core_migration"
    in_test_dir = any(part in ProductFiles.TEST_DIRS for part in parts[2:-1])
    if in_product and in_test_dir and not name.endswith((".py", ".ambr")):
        return "test_data"
    if name.endswith((".md", ".mdx")):
        return "markdown"
    if parts[0] == "rust":
        return "rust"
    if parts[0] == "nodejs":
        return "nodejs"
    if path.startswith(".github/workflows/"):
        return "workflow"
    if parts[0] == ".github":
        return "github_other"
    if parts[0] == ".depot":
        return "depot"
    if parts[0] in ("bin", "docker", "tools"):
        return parts[0]
    if path in ("package.json", "pnpm-lock.yaml"):
        return "root_js_deps"
    if parts[0] == "frontend":
        return "frontend"
    return None


def is_backend_product_python(path: str) -> bool:
    return unit_of(path) is not None and path.endswith(".py") and companion_kind(path) is None


def is_product_snapshot(path: str) -> bool:
    return unit_of(path) is not None and path.endswith(".ambr") and companion_kind(path) is None


@dataclass(frozen=True)
class CompanionKind:
    name: str
    share: float
    files: int
    same_product: float = 0.0


class Companions:
    """Files of other kinds that real PRs carry beside a backend product change: Markdown, frontend code, workflows,
    Rust and so on. These decide whether today's selector trusts a test-only cascade, so a diff without them cannot
    show a miss on that rule."""

    # Measured on master, first-parent, over the eight weeks to 2026-12-02: `share` is the share of commits with a
    # backend product Python change that also change a file of the kind, and `files` the median count of such files
    # (for migrations, one added migration). `same_product` is the share of those files that sit in a product the
    # commit changes. Kinds with almost no history still show up at FLOOR, so rare combinations get built too.
    KINDS = (
        CompanionKind("markdown", 0.295, 1, same_product=0.55),
        CompanionKind("product_frontend", 0.274, 3, same_product=0.85),
        CompanionKind("frontend", 0.145, 2),
        CompanionKind("product_migration", 0.071, 1, same_product=0.9),
        CompanionKind("skills_data", 0.040, 1, same_product=0.55),
        CompanionKind("mobile_desktop", 0.038, 1),
        CompanionKind("test_data", 0.013, 1, same_product=1.0),
        CompanionKind("warehouse_sources", 0.013, 7),
        CompanionKind("workflow", 0.010, 1),
        CompanionKind("prompt", 0.008, 1, same_product=0.95),
        CompanionKind("nodejs", 0.007, 4),
        CompanionKind("root_js_deps", 0.006, 1),
        CompanionKind("core_migration", 0.005, 1),
        CompanionKind("rust", 0.004, 4),
        CompanionKind("owners", 0.0, 1, same_product=1.0),
        # Each kind takes the same two draws from the companion generator, so these kinds come last to leave the
        # draws of the kinds above unchanged for a given seed and index.
        CompanionKind("github_other", 0.015, 1),
        CompanionKind("tools", 0.006, 2),
        CompanionKind("bin", 0.003, 1),
        CompanionKind("depot", 0.003, 1),
        CompanionKind("docker", 0.001, 1),
    )
    FLOOR = 0.02
    MIGRATION_KINDS = ("product_migration", "core_migration")

    def __init__(self, base: BaseTree, changes: ContentChanges) -> None:
        self.changes = changes
        self.pools: dict[str, list[str]] = {}
        for file in base.files:
            kind = companion_kind(file)
            if kind is not None:
                self.pools.setdefault(kind, []).append(file)

    def _in_unit(self, files: list[str], unit: str | None) -> list[str]:
        """The files of `unit`, or all of them when there is no unit or the unit has none."""
        if unit is None:
            return files
        return [file for file in files if unit_of(file) == unit] or files

    def _files(self, rng: random.Random, kind: CompanionKind, unit: str | None) -> list[Mutation]:
        pool = self.pools.get(kind.name, [])
        if kind.name in self.MIGRATION_KINDS:
            markers = [file for file in pool if file.endswith("/migrations/max_migration.txt")]
            markers = self._in_unit(markers, unit)
            if not markers:
                return []
            return self.changes.added_migration(rng, parent_of(rng.choice(markers)))
        pool = self._in_unit(pool, unit)
        picked = rng.sample(pool, min(len(pool), rng.randint(1, kind.files)))
        return [self.changes.change(rng, file) for file in picked]

    def outside_products(self, rng: random.Random, name: str) -> list[Mutation]:
        """One file of kind `name` outside products/, or an added migration for core_migration."""
        if name in self.MIGRATION_KINDS:
            return self._files(rng, CompanionKind(name, 0.0, 1), None)
        pool = [file for file in self.pools.get(name, []) if not file.startswith("products/")]
        return [self.changes.change(rng, rng.choice(pool))] if pool else []

    def draw(self, rng: random.Random, mutations: list[Mutation]) -> list[Mutation]:
        """Companions for a diff with a backend product change, skipping the kinds the diff already holds. The
        shares were measured on diffs with backend product Python, so any diff without a product change gets none.
        A diff whose product files are snapshots only gets the same shares, since master has too few such commits
        to measure their own."""
        units = sorted(
            {
                m.path.split("/")[1]
                for m in mutations
                if is_backend_product_python(m.path) or is_product_snapshot(m.path)
            }
        )
        if not units:
            return []
        present = {companion_kind(mutation.path) for mutation in mutations}
        drawn: list[Mutation] = []
        for kind in self.KINDS:
            roll = rng.random()
            unit = rng.choice(units) if rng.random() < kind.same_product else None
            if roll >= max(kind.share, self.FLOOR) or kind.name in present:
                continue
            drawn.extend(self._files(rng, kind, unit))
        return drawn


class MixedDiffs:
    """The `strata` shape: seeded diffs that weight rare kinds of file and rare templates over what real PRs look
    like. Diff `index` under seed `seed` is always the same diff for the same base tree and Hoglint answer."""

    CODE_KINDS = ("isolated_internal", "contract", "non_isolated_code")
    # Decided per Python file, so diffs with many files carry several import changes. That weights the rare
    # graph-changing diffs this shape is for.
    IMPORT_SHARE = 0.15
    SIZES = ((1, 25), (2, 25), (3, 18), (4, 12), (5, 8), (6, 4), (8, 3), (10, 3), (15, 2))
    TEMPLATES = (
        ("random", 30),
        ("product_plus_core", 20),
        ("dependency_chain", 15),
        ("cycle", 8),
        ("boundary_move", 12),
        ("real_mutations", 15),
    )

    def __init__(self, base: BaseTree, strata: FileStrata, seed: int) -> None:
        self.base = base
        self.strata = strata
        self.seed = seed
        self.changes = ContentChanges(base, strata, self.IMPORT_SHARE)
        self.edges = sorted((importer, imported) for importer, deps in base.imports.items() for imported in deps)
        self.cycles = sorted((a, b) for a, b in self.edges if a < b and a in base.imports.get(b, set()))

    def spec(self, index: int) -> DiffSpec:
        rng = random.Random(f"{self.seed}:{index}")
        template = rng.choices([name for name, _ in self.TEMPLATES], [weight for _, weight in self.TEMPLATES])[0]
        size = rng.choices([size for size, _ in self.SIZES], [weight for _, weight in self.SIZES])[0]
        mutations = getattr(self, f"_{template}")(rng)
        while len(mutations) < size:
            mutations.append(self.changes.change(rng, self.strata.pick(rng)))
        unique = unique_by_path(mutations)
        scenario = SelectorScenario.pick(rng).name
        description = f"strata {template}, {len(unique)} files, selector {scenario}"
        return DiffSpec(f"strata-{self.seed}-{index}", tuple(unique), scenario, description, self.seed, index, template)

    def _random(self, rng: random.Random) -> list[Mutation]:
        return [self.changes.change(rng, self.strata.pick(rng))]

    def _product_plus_core(self, rng: random.Random) -> list[Mutation]:
        product = self.strata.pick(
            rng, rng.choice(["unit:contract", "unit:non_isolated_code", "unit:model", "unit:isolated_internal"])
        )
        core = self.strata.pick(rng, rng.choice(["core_python", "core_settings", "core_model", "core_test", "schema"]))
        return [self.changes.change(rng, product), self.changes.change(rng, core)]

    def _code_of(self, rng: random.Random, unit: str) -> str | None:
        return self.strata.pick_in_unit(rng, unit, self.CODE_KINDS)

    def _dependency_chain(self, rng: random.Random) -> list[Mutation]:
        importer, imported = rng.choice(self.edges)
        files = [
            self.strata.pick_in_unit(rng, imported, ("contract", "non_isolated_code")),
            self._code_of(rng, importer),
        ]
        further = sorted(self.base.imports.get(imported, set()))
        if further and rng.random() < 0.5:
            files.append(self.strata.pick_in_unit(rng, rng.choice(further), ("contract", "non_isolated_code")))
        return [self.changes.change(rng, file) for file in files if file is not None]

    def _cycle(self, rng: random.Random) -> list[Mutation]:
        if not self.cycles:
            return self._dependency_chain(rng)
        first, second = rng.choice(self.cycles)
        files = [self._code_of(rng, first), self._code_of(rng, second)]
        return [self.changes.change(rng, file) for file in files if file is not None]

    def _boundary_move(self, rng: random.Random) -> list[Mutation]:
        """Moves a file to where another admission or claiming rule applies."""
        source = self.strata.pick(
            rng, rng.choice(["unit:isolated_internal", "unit:non_isolated_code", "unit:prompt", "unit:test_module"])
        )
        unit = source.split("/")[1]
        name = source.rsplit("/", 1)[-1]
        targets = [
            f"products/{unit}/frontend/{name}",
            f"products/{unit}/docs/{name}",
            f"products/{rng.choice(self.base.units)}/backend/{name}",
            f"posthog/{name}",
            f"products/{unit}/backend/test/{name}",
        ]
        target = rng.choice(
            [path for path in targets if path not in self.base.file_set and path != source]
            or [f"posthog/{SIM_NAME}_{name}"]
        )
        return [Mutation("rename", source, target)]

    def _real_mutations(self, rng: random.Random) -> list[Mutation]:
        """Real Git changes that alter the import graph: deletes, renames, added files and import changes, from
        product code and from core code."""
        kind = rng.choice(["delete", "rename", "import", "add"])
        source = self.strata.pick(
            rng,
            rng.choice(
                ["unit:isolated_internal", "unit:contract", "unit:non_isolated_code", "core_python", "core_test"]
            ),
        )
        if kind == "delete":
            return [Mutation("delete", source)]
        if kind == "rename":
            other = rng.choice(self.base.units)
            return [Mutation("rename", source, f"products/{other}/backend/{SIM_NAME}_{source.rsplit('/', 1)[-1]}")]
        if kind == "add":
            return [self.changes.added_file(rng, parent_of(source))]
        return [self.changes.import_change(rng, source)]


def deciding_glob(path: str, patterns: list[str]) -> str | None:
    """The pattern that makes `path` match, read the way postmono.toml reads its lists: the last pattern that
    matches decides, and a `!` pattern removes the path. None when the path does not match."""
    candidate = PurePosixPath(path)
    deciding = None
    for pattern in patterns:
        if pattern.startswith("!"):
            if candidate.full_match(pattern[1:]):
                deciding = None
        elif candidate.full_match(pattern):
            deciding = pattern
    return deciding


class StartRule:
    """The `[admit]` lists of postmono.toml. A `start_only` file starts the plan and asks for nothing, and a `joins`
    or `joins_always` file counts only once another file started it. Only the policy names these files, so the
    generator reads them from there to build the diffs where both meet and nothing is admitted."""

    def __init__(self, admit: dict[str, list[str]]) -> None:
        self.paths = admit.get("paths", [])
        self.start_only = admit.get("start_only", [])
        self.joins = admit.get("joins", [])
        self.joins_always = admit.get("joins_always", [])
        self.runtime = admit.get("runtime", [])

    @classmethod
    def load(cls, config_path: Path) -> "StartRule":
        return cls(load_policy(config_path)["admit"])

    def starter_glob(self, path: str) -> str | None:
        """The `start_only` glob of a file that starts the plan and asks for nothing, or None."""
        if deciding_glob(path, self.runtime) or not deciding_glob(path, self.paths):
            return None
        return deciding_glob(path, self.start_only)

    def joiner_glob(self, path: str) -> str | None:
        """The `joins` glob of a file that starts nothing on its own, or None."""
        if deciding_glob(path, self.runtime) or deciding_glob(path, self.paths):
            return None
        return deciding_glob(path, self.joins)

    def always_joiner_glob(self, path: str) -> str | None:
        """The `joins_always` glob of a file that starts nothing on its own, or None."""
        if deciding_glob(path, self.runtime) or deciding_glob(path, self.paths):
            return None
        return deciding_glob(path, self.joins_always)


@dataclass(frozen=True, kw_only=True, slots=True, order=True)
class GlobGroup:
    """Base files grouped by the glob that admits them and their product. Sorts by glob, then product."""

    glob: str
    unit: str


class RealisticDiffs:
    """The default `mixed` shape: seeded diffs shaped like recent backend PRs on master. Most change one product's
    code together with its tests and snapshots, a few only its tests, some reach into core or a second product, a
    share add files or a migration, and sizes run from one file to thirty with a median near six. A diff with a
    backend product change also carries companions of other kinds at the rates master shows (see Companions). Diff
    `index` under seed `seed` is always the same diff for the same base tree and Hoglint answer.

    A floor share of diffs take shapes master almost never shows but that decide what runs, such as a file that
    starts the plan without asking for anything beside product inputs that only join a started plan."""

    CODE_KINDS = MixedDiffs.CODE_KINDS
    # Weights chosen so the median is 6 files, the 90th percentile 22, and 18% of diffs touch more than 15 files.
    SIZES = (
        (1, 10),
        (2, 10),
        (3, 9),
        (4, 8),
        (5, 7),
        (6, 7),
        (8, 10),
        (10, 8),
        (12, 6),
        (15, 7),
        (18, 4),
        (22, 6),
        (30, 8),
    )
    # product_tests is the share of master commits with a backend product change whose product files are all
    # tests and snapshots, over the same window as Companions.KINDS. product_snapshots, whose product files are all
    # snapshots, is rarer than that on master and gets the Companions.FLOOR share.
    TEMPLATES = (
        ("one_product", 51),
        ("product_tests", 4),
        ("product_snapshots", 2),
        ("product_and_core", 15),
        ("core_package", 10),
        ("two_products", 15),
        ("structural", 3),
    )
    # The kinds of a product's files a diff picks after its first code file and its first test. `other` is any
    # file of the product.
    UNIT_KINDS = (
        ("code", 35),
        ("test_module", 25),
        ("frontend", 14),
        ("model", 6),
        ("test_helper", 5),
        ("test_fixture", 3),
        ("migration", 2),
        ("other", 10),
    )
    # The share of diffs that turn one Python modify into an import change, decided once per diff because a share
    # per file grows with diff size. Target: about 12% of diffs add or drop an import of another product, as
    # recent backend PRs on master do. The share is higher than that target because some diffs hold no Python
    # modify and some import changes import a core model. Each import change makes the simulation rerun Hoglint
    # on the head tree.
    IMPORT_SHARE = 0.16
    CORE_STRATA = ("core_python", "core_test", "core_model", "core_settings", "core_migration", "schema", "dependency")
    ADD_SHARE = 0.3
    ADD_KINDS = (("frontend", 30), ("code", 30), ("test", 20), ("migration", 20))
    # About half of the test-only commits on master also change a file outside products/.
    OUTSIDE_BESIDE_TESTS = 0.5
    # The kind of that file: the number of test-only commits with a file outside products/ that hold a file of
    # the kind, over the same window as Companions.KINDS, out of OUTSIDE_COMMITS. `core` is a file of CORE_STRATA.
    # A commit can hold several kinds. Kinds below Companions.FLOOR get the floor.
    OUTSIDE_KINDS = (
        ("core", 134),
        ("markdown", 31),
        ("frontend", 21),
        ("github_other", 10),
        ("tools", 8),
        ("depot", 5),
        ("core_migration", 5),
        ("nodejs", 4),
        ("workflow", 4),
        ("rust", 2),
        ("bin", 1),
        ("root_js_deps", 1),
        ("docker", 0),
    )
    OUTSIDE_COMMITS = 146
    # A `start_only` file beside a `joins` file with no admitted file. One master commit in the window of
    # Companions.KINDS has this shape, so it gets the floor. It takes the place of the template drawn for the diff
    # (see _rare_template).
    START_ONLY_JOIN_SHARE = Companions.FLOOR
    # Test-only diffs whose tests the selector runs in a Django segment, such as signals emission tests in temporal.
    # In the same window, 1 of 258 test-only commits holds such a test, and 44 of 6,712 commits with a backend
    # product change do, so it gets the floor. It takes the place of the drawn template like START_ONLY_JOIN_SHARE.
    DJANGO_PRODUCT_TESTS_SHARE = Companions.FLOOR
    # A `start_only` file beside a `joins_always` file with no admitted file. In the same window, none of the 936
    # commits with a joining file and nothing admitted holds a `joins_always` file, so it gets the floor. It takes the
    # place of the drawn template like START_ONLY_JOIN_SHARE, so the shape shows in that share of all diffs and not
    # only in that share of the start_only_join diffs.
    START_ONLY_JOIN_ALWAYS_SHARE = Companions.FLOOR
    # More changed non-test Python files than the selector's MAX_CHANGED_FILES, which always requests a full run. In
    # the same window, 29 of 15,094 commits have that many, so it gets the floor, and it takes the place of the drawn
    # template like START_ONLY_JOIN_SHARE. MANY_FILES_CORE_SHARE is the share of such commits that also change a
    # [shared] file.
    MANY_FILES_SHARE = Companions.FLOOR
    MANY_FILES_CORE_SHARE = 0.6
    # The share of picks from core_python that take a high-fanout file, for which the selector requests a full run. In
    # the same window, 274 of the 2,786 commits that change core Python change one of them. Among thousands of core
    # files, a uniform pick would almost never take one of the few dozen on the list.
    HIGH_FANOUT_SHARE = 0.1

    def __init__(self, base: BaseTree, strata: FileStrata, seed: int, start_rule: StartRule) -> None:
        self.base = base
        self.strata = strata
        self.seed = seed
        self.starters = self._grouped(start_rule.starter_glob)
        self.joiners = self._grouped(start_rule.joiner_glob)
        self.always_joiners = self._grouped(start_rule.always_joiner_glob)
        self.changes = ContentChanges(base, strata, import_share=0.0)
        self.companions = Companions(base, self.changes)
        self.edges = sorted((importer, imported) for importer, deps in base.imports.items() for imported in deps)
        self.code_units = [unit for unit in base.units if self._pool(unit, "code")]
        self.core_strata = [name for name in self.CORE_STRATA if name in strata.core]
        selector = SelectorRules(base.root or REPO_ROOT)
        self.django_tests = self._django_tests(selector)
        self.is_test = selector.is_test
        self.max_changed_files = selector.module.MAX_CHANGED_FILES
        self.high_fanout = sorted(selector.module._load_high_fanout_files() & base.file_set)

    def _with_import_change(self, rng: random.Random, mutations: list[Mutation]) -> list[Mutation]:
        """The diff with one of its Python modifies turned into an import change."""
        python = [
            index
            for index, mutation in enumerate(mutations)
            if mutation.kind == "modify" and mutation.path.endswith(".py")
        ]
        if not python:
            return mutations
        index = rng.choice(python)
        changed = list(mutations)
        changed[index] = self.changes.import_change(rng, mutations[index].path)
        return changed

    def _grouped(self, glob_of: Callable[[str], str | None]) -> dict[GlobGroup, list[str]]:
        """The base files `glob_of` gives a glob for, by that glob and their product ("" outside products/)."""
        grouped: dict[GlobGroup, list[str]] = {}
        for file in self.base.files:
            glob = glob_of(file)
            if glob is not None:
                grouped.setdefault(GlobGroup(glob=glob, unit=unit_of(file) or ""), []).append(file)
        return grouped

    def _pick_grouped(self, rng: random.Random, grouped: dict[GlobGroup, list[str]]) -> str:
        """A glob and product first, then a file, so the vendor tree weighs no more than one product's owners file."""
        return rng.choice(grouped[rng.choice(sorted(grouped))])

    def _rare_template(self, rng: random.Random, template: str) -> str:
        """The template, or a shape too rare on master to weigh among TEMPLATES. The roll uses its own generator, so
        a diff that keeps its template keeps every draw it had for its seed and index."""
        roll = rng.random()
        if roll < self.START_ONLY_JOIN_SHARE:
            return "start_only_join"
        if roll < self.START_ONLY_JOIN_SHARE + self.DJANGO_PRODUCT_TESTS_SHARE:
            return "django_product_tests"
        if roll < self.START_ONLY_JOIN_SHARE + self.DJANGO_PRODUCT_TESTS_SHARE + self.START_ONLY_JOIN_ALWAYS_SHARE:
            return "start_only_join_always"
        if roll < (
            self.START_ONLY_JOIN_SHARE
            + self.DJANGO_PRODUCT_TESTS_SHARE
            + self.START_ONLY_JOIN_ALWAYS_SHARE
            + self.MANY_FILES_SHARE
        ):
            return "many_files"
        return template

    def spec(self, index: int) -> DiffSpec:
        rng = random.Random(f"{self.seed}:{index}")
        template = rng.choices([name for name, _ in self.TEMPLATES], [weight for _, weight in self.TEMPLATES])[0]
        size = rng.choices([size for size, _ in self.SIZES], [weight for _, weight in self.SIZES])[0]
        template = self._rare_template(random.Random(f"{self.seed}:{index}:rare"), template)
        unique = unique_by_path(getattr(self, f"_{template}")(rng, size))
        if rng.random() < self.IMPORT_SHARE:
            unique = self._with_import_change(rng, unique)
        scenario = SelectorScenario.pick(rng).name
        # A separate generator, so the rest of diff `index` stays what it was before companions were drawn.
        companions = self.companions.draw(random.Random(f"{self.seed}:{index}:companions"), unique)
        unique = unique_by_path([*unique, *companions])
        description = f"{template}, {len(unique)} files, selector {scenario}"
        return DiffSpec(f"mix-{self.seed}-{index}", tuple(unique), scenario, description, self.seed, index, template)

    def _core_file(self, rng: random.Random, stratum: str) -> str:
        if stratum == "core_python" and self.high_fanout and rng.random() < self.HIGH_FANOUT_SHARE:
            return rng.choice(self.high_fanout)
        return self.strata.pick(rng, stratum)

    def _pool(self, unit: str, kind: str) -> list[str]:
        if kind == "other":
            return self.base.by_unit.get(unit, [])
        kinds = self.CODE_KINDS if kind == "code" else (kind,)
        return [file for name in kinds for file in self.strata.product.get(name, {}).get(unit, [])]

    def _django_tests(self, selector: SelectorRules) -> dict[str, list[str]]:
        """Each product's test modules that the selector runs in a Django segment, for the products that have any."""
        django_tests: dict[str, list[str]] = {}
        for unit in self.base.units:
            for test in self._pool(unit, "test_module"):
                if test.endswith(".py") and any(selector.segments([test]).values()):
                    django_tests.setdefault(unit, []).append(test)
        return django_tests

    def _pick(self, rng: random.Random, pool: list[str], taken: set[str]) -> str | None:
        free = [file for file in pool if file not in taken]
        return rng.choice(free) if free else None

    def _snapshot_of(self, test_module: str) -> str | None:
        name = test_module.rsplit("/", 1)[-1]
        if not name.endswith(".py"):
            return None
        snapshot = f"{parent_of(test_module)}/__snapshots__/{name.removesuffix('.py')}.ambr"
        return snapshot if snapshot in self.base.file_set else None

    def _unit_adds(self, rng: random.Random, unit: str) -> list[Mutation]:
        kind = rng.choices([name for name, _ in self.ADD_KINDS], [weight for _, weight in self.ADD_KINDS])[0]
        if kind == "migration":
            markers = [file for file in self.base.by_unit[unit] if file.endswith("/migrations/max_migration.txt")]
            if markers:
                return self.changes.added_migration(rng, parent_of(rng.choice(markers)))
            kind = "code"
        if kind == "frontend":
            frontend = self._pool(unit, "frontend")
            if frontend:
                directory = parent_of(rng.choice(frontend))
                return [Mutation("add", f"{directory}/PostmonoSimAdded{rng.randrange(1000)}.tsx")]
            kind = "code"
        pool = self._pool(unit, "test_module" if kind == "test" else "code")
        python = [file for file in pool if file.endswith(".py")]
        if not python:
            return []
        return [self.changes.added_file(rng, parent_of(rng.choice(python)), test=kind == "test")]

    def _product_change(self, rng: random.Random, unit: str, size: int) -> list[Mutation]:
        """Up to `size` files of one product: a code file and a test first, each test with its snapshot."""
        mutations = self._unit_adds(rng, unit) if rng.random() < self.ADD_SHARE else []
        taken = {mutation.path for mutation in mutations}
        kinds = rng.choices([name for name, _ in self.UNIT_KINDS], [weight for _, weight in self.UNIT_KINDS], k=size)
        for kind in ["code", "test_module", *kinds]:
            if len(mutations) >= size:
                break
            file = self._pick(rng, self._pool(unit, kind), taken)
            if file is None:
                continue
            taken.add(file)
            mutations.append(self.changes.change(rng, file))
            snapshot = self._snapshot_of(file) if kind == "test_module" else None
            if snapshot is not None and snapshot not in taken and len(mutations) < size:
                taken.add(snapshot)
                mutations.append(Mutation("modify", snapshot))
        return mutations

    def _unit_for(self, rng: random.Random, size: int) -> str:
        """A product with room for a diff of `size` files, since large diffs come from large products."""
        roomy = [unit for unit in self.code_units if len(self.base.by_unit[unit]) >= 2 * size]
        return rng.choice(roomy or self.code_units)

    def _one_product(self, rng: random.Random, size: int) -> list[Mutation]:
        return self._product_change(rng, self._unit_for(rng, size), size)

    def _snapshots(self, unit: str) -> list[str]:
        return [file for file in self.base.by_unit[unit] if is_product_snapshot(file) and "/__snapshots__/" in file]

    def _outside_products(self, rng: random.Random) -> list[Mutation]:
        """One file outside products/, of a kind drawn at the rate test-only commits carry it."""
        weights = [max(count / self.OUTSIDE_COMMITS, Companions.FLOOR) for _, count in self.OUTSIDE_KINDS]
        name = rng.choices([name for name, _ in self.OUTSIDE_KINDS], weights)[0]
        if name != "core":
            return self.companions.outside_products(rng, name)
        if not self.core_strata:
            return []
        return [self.changes.change(rng, self._core_file(rng, rng.choice(self.core_strata)))]

    def _tests_with_snapshots(self, rng: random.Random, tests: list[str], size: int) -> list[Mutation]:
        """Up to `size` of the test modules with their snapshots, and at the rate of master's test-only commits a
        file outside products/. The old selector trusts such a diff as a test-only cascade only while every other
        file in it is one it exempts, so the companions and the file outside products/ decide the answer."""
        mutations: list[Mutation] = []
        taken: set[str] = set()
        while len(mutations) < size:
            test = self._pick(rng, tests, taken)
            if test is None:
                break
            taken.add(test)
            mutations.append(self.changes.change(rng, test))
            snapshot = self._snapshot_of(test)
            if snapshot is not None and len(mutations) < size:
                mutations.append(Mutation("modify", snapshot))
        if rng.random() < self.OUTSIDE_BESIDE_TESTS:
            mutations.extend(self._outside_products(rng))
        return mutations

    def _product_tests(self, rng: random.Random, size: int) -> list[Mutation]:
        """Test modules of one product with their snapshots."""
        tested = [unit for unit in self.code_units if self._pool(unit, "test_module")]
        if not tested:
            return self._one_product(rng, size)
        unit = rng.choice(tested)
        tests = [file for file in self._pool(unit, "test_module") if file.endswith(".py")]
        return self._tests_with_snapshots(rng, tests, size)

    def _django_product_tests(self, rng: random.Random, size: int) -> list[Mutation]:
        """Test modules of one product that the selector runs in a Django segment, with their snapshots, so the
        selector's Django subset is not empty for a diff of product tests."""
        if not self.django_tests:
            return self._product_tests(rng, size)
        unit = rng.choice(sorted(self.django_tests))
        return self._tests_with_snapshots(rng, self.django_tests[unit], size)

    def _product_snapshots(self, rng: random.Random, size: int) -> list[Mutation]:
        """Snapshots of one product beside a file outside products/, which every such commit on master has. With
        no Python file in the diff, the selector's answer comes from the snapshots' sibling tests alone."""
        snapshotted = [unit for unit in self.base.units if self._snapshots(unit)]
        if not snapshotted:
            return self._product_tests(rng, size)
        snapshots = self._snapshots(rng.choice(snapshotted))
        picked = rng.sample(snapshots, min(len(snapshots), size))
        return [*(Mutation("modify", file) for file in picked), *self._outside_products(rng)]

    def _product_and_core(self, rng: random.Random, size: int) -> list[Mutation]:
        if not self.core_strata:
            return self._one_product(rng, size)
        core_count = rng.randint(1, max(1, min(3, size // 2)))
        product_size = max(1, size - core_count)
        mutations = self._product_change(rng, self._unit_for(rng, product_size), product_size)
        for _ in range(core_count):
            mutations.append(self.changes.change(rng, self._core_file(rng, rng.choice(self.core_strata))))
        return mutations

    def _core_package(self, rng: random.Random, size: int) -> list[Mutation]:
        """Core code with its tests, from one package such as posthog/api."""
        if "core_python" not in self.strata.core:
            return self._one_product(rng, size)
        source = self._core_file(rng, "core_python")
        package = "/".join(source.split("/")[:2])
        pool = [file for file in self.base.files if file.startswith(f"{package}/")]
        tests = [file for file in pool if file.rsplit("/", 1)[-1].startswith("test_")]
        mutations = [self.changes.added_file(rng, parent_of(source))] if rng.random() < self.ADD_SHARE else []
        taken = {source, *(mutation.path for mutation in mutations)}
        mutations.append(self.changes.change(rng, source))
        test = self._pick(rng, tests, taken)
        if test is not None:
            taken.add(test)
            mutations.append(self.changes.change(rng, test))
        while len(mutations) < size:
            file = self._pick(rng, pool, taken)
            if file is None:
                break
            taken.add(file)
            mutations.append(self.changes.change(rng, file))
        return mutations

    def _two_products(self, rng: random.Random, size: int) -> list[Mutation]:
        """Two products that import one another, each with its code and tests."""
        if self.edges:
            first, second = rng.choice(self.edges)
        elif len(self.code_units) > 1:
            first, second = rng.sample(self.code_units, 2)
        else:
            return self._one_product(rng, size)
        half = max(1, size // 2)
        return self._product_change(rng, first, half) + self._product_change(rng, second, max(1, size - half))

    def _start_only_join(self, rng: random.Random, size: int) -> list[Mutation]:
        """A file that starts the plan and asks for nothing, beside one or two product inputs that only join a
        started plan, and no admitted file. The backend filter starts today's jobs for the first file, and
        turbo-discover.js then counts the others toward their products, so PostMono must start the plan too."""
        if not self.starters or not self.joiners:
            return self._one_product(rng, size)
        mutations = [self.changes.change(rng, self._pick_grouped(rng, self.starters))]
        for _ in range(rng.randint(1, 2)):
            mutations.append(self.changes.change(rng, self._pick_grouped(rng, self.joiners)))
        return mutations

    def _start_only_join_always(self, rng: random.Random, size: int) -> list[Mutation]:
        """A file that starts the plan and asks for nothing, beside a `joins_always` file and sometimes a `joins`
        file, and no admitted file. Turbo counts a `joins_always` file toward its packages once the jobs start, so
        PostMono must place it too."""
        if not self.starters or not self.always_joiners:
            return self._one_product(rng, size)
        mutations = [self.changes.change(rng, self._pick_grouped(rng, self.starters))]
        mutations.append(self.changes.change(rng, self._pick_grouped(rng, self.always_joiners)))
        if self.joiners and rng.random() < 0.5:
            mutations.append(self.changes.change(rng, self._pick_grouped(rng, self.joiners)))
        return mutations

    def _many_files(self, rng: random.Random, size: int) -> list[Mutation]:
        """Code modules of products in a random order, one more than MAX_CHANGED_FILES up to ten more, and at the
        share master shows a few core modules too."""
        count = self.max_changed_files + 1 + rng.randrange(10)
        mutations: list[Mutation] = []
        if "core_python" in self.strata.core and rng.random() < self.MANY_FILES_CORE_SHARE:
            mutations = [Mutation("modify", self._core_file(rng, "core_python")) for _ in range(rng.randint(1, 3))]
        for unit in rng.sample(self.code_units, len(self.code_units)):
            code = [file for file in self._pool(unit, "code") if file.endswith(".py") and not self.is_test(file)]
            for file in rng.sample(code, len(code)):
                if len(mutations) >= count:
                    return mutations
                mutations.append(Mutation("modify", file))
        return mutations

    def _structural(self, rng: random.Random, size: int) -> list[Mutation]:
        """A deleted or moved product module, with the rest of the diff in the same product."""
        unit = self._unit_for(rng, size)
        source = rng.choice(self._pool(unit, "code"))
        if rng.random() < 0.5:
            moved = Mutation("delete", source)
        else:
            other = rng.choice(self.base.units)
            moved = Mutation("rename", source, f"products/{other}/backend/{SIM_NAME}_{source.rsplit('/', 1)[-1]}")
        return [moved, *self._product_change(rng, unit, max(0, size - 1))]


@dataclass
class SimulationReport:
    """Counts across all diffs. Compared runs are the only ones that can pass; executed-only runs had no old answer.
    Every diff counts toward its template once, with its outcome, oracle errors included."""

    diffs: int = 0
    clean: int = 0
    compared_runs: int = 0
    executed_only_runs: int = 0
    no_plan_runs: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    extra_reasons: dict[str, int] = field(default_factory=dict)
    extra_examples: dict[str, str] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)
    templates: dict[str, dict[str, int]] = field(default_factory=dict)

    def _count_template(self, spec: DiffSpec, outcome: str) -> None:
        outcomes = self.templates.setdefault(spec.template or "none", {"clean": 0, "failed": 0, "oracle_error": 0})
        outcomes[outcome] += 1

    def add_error(self, spec: DiffSpec, error: str) -> None:
        self.errors.append({"id": spec.id, "error": error})
        self._count_template(spec, "oracle_error")

    def add(self, spec: DiffSpec, result: dict[str, Any]) -> None:
        self.diffs += 1
        self._count_template(spec, "clean" if result["clean"] else "failed")
        self.clean += result["clean"]
        for run_result in result["runs"]:
            if "error" in run_result:
                self.no_plan_runs += 1
            if run_result["compared"]:
                self.compared_runs += 1
            elif "error" not in run_result:
                self.executed_only_runs += 1
            for item, reason in run_result.get("extras", {}).items():
                kinds = reason.split(" (", 1)[0]
                self.extra_reasons[kinds] = self.extra_reasons.get(kinds, 0) + 1
                self.extra_examples.setdefault(kinds, f"{spec.id} {run_result['stage']}: {item}: {reason}")
        if not result["clean"]:
            self.failures.append({"spec": spec.as_json(), "problems": problems_of(result)})

    def lines(self) -> list[str]:
        lines = [
            f"{self.clean}/{self.diffs} diffs clean; {self.compared_runs} compared runs, "
            f"{self.executed_only_runs} executed-only runs (not compared), "
            f"{self.no_plan_runs} runs with no plan (failed: CI has no full fallback yet); "
            f"{len(self.failures)} failures, {len(self.errors)} diffs the oracle could not build"
        ]
        for failure in self.failures:
            lines.append(f"FAILURE {failure['spec']['id']}: {failure['problems'][:5]}")
        for error in self.errors:
            lines.append(f"ORACLE ERROR {error['id']}: {error['error']}")
        lines.append("diffs by template:")
        for template, outcomes in sorted(self.templates.items(), key=lambda item: -sum(item[1].values())):
            lines.append(
                f"  {sum(outcomes.values()):6d}  {template} ({outcomes['clean']} clean, {outcomes['failed']} failed, "
                f"{outcomes['oracle_error']} oracle errors)"
            )
        lines.append(f"  {self.diffs + len(self.errors):6d}  total")
        lines.append("extra items by reason (run-weighted):")
        for reason, count in sorted(self.extra_reasons.items(), key=lambda item: -item[1]):
            lines.append(f"  {count:6d}  {reason}, e.g. {self.extra_examples[reason]}")
        return lines


def problems_of(result: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    if not result["compared_runs"]:
        problems.append("no compared run")
    for run_result in result["runs"]:
        where = f"{run_result['stage']}/full_pass={str(run_result['full_pass']).lower()}"
        if "error" in run_result:
            fallback = "the full fallback covered it" if run_result["fallback"] else "no fallback"
            problems.append(f"{where}: no plan ({fallback}): {run_result['error'][:200]}")
        problems.extend(f"{where}: MISSING {item}" for item in run_result.get("missing", []))
    problems.extend(f"FLOOR {violation}" for violation in result["floor"])
    return problems


def error_class(error: str) -> str:
    """The part of a planner error before the first colon on its last line, such as `ValueError`."""
    lines = error.strip().splitlines() or [""]
    return lines[-1].split(":", 1)[0].strip()


def failure_signature(result: dict[str, Any]) -> frozenset[str]:
    """What a failing result is about, whichever stage showed it: the items PostMono missed, the floor rules it
    broke, and the class of each planner error the full fallback did not cover."""
    signature: set[str] = {f"unknown stage {stage}" for stage in result.get("unknown_old_stages", [])}
    if not result["compared_runs"]:
        signature.add("no compared run")
    for run_result in result["runs"]:
        if "error" in run_result and not run_result["fallback"]:
            signature.add(f"no plan: {error_class(run_result['error'])}")
        signature.update(f"MISSING {item}" for item in run_result.get("missing", []))
    signature.update(f"FLOOR {violation}" for violation in result["floor"])
    return frozenset(signature)


class Shrinker:
    """Removes mutations one at a time, in one pass, while the diff still shows the original failure. A trial that
    fails some other way does not count, so the shrunk case keeps the original miss instead of drifting to a
    different bug."""

    def __init__(self, runner: "SimulationRunner") -> None:
        self.runner = runner

    def fails(self, spec: DiffSpec, signature: frozenset[str]) -> dict[str, Any] | None:
        try:
            case = self.runner.build(spec)
        except (RuntimeError, OSError, ValueError):
            return None
        result = self.runner.check(case)
        if result["clean"] or not signature <= failure_signature(result):
            return None
        return case

    def shrink(self, spec: DiffSpec, case: dict[str, Any], result: dict[str, Any]) -> dict[str, Any] | None:
        """The smallest failing case found, or None when no mutation could go."""
        signature = failure_signature(result)
        mutations = list(spec.mutations)
        smallest = None
        index = 0
        while index < len(mutations) and len(mutations) > 1:
            trial = mutations[:index] + mutations[index + 1 :]
            failing = self.fails(spec.with_mutations(trial), signature)
            if failing is None:
                index += 1
                continue
            mutations, smallest = trial, failing
        if smallest is None:
            return None
        smallest["id"] = f"shrunk-{spec.id}"
        smallest["description"] = f"Shrunk from {len(spec.mutations)} mutations of {spec.id}: {spec.description}"
        smallest["source"]["shrunk_from"] = {
            "id": spec.id,
            "mutations": [mutation.as_json() for mutation in spec.mutations],
            "problems": problems_of(result),
        }
        return smallest


class SimulationRunner:
    def __init__(self, builder: CaseBuilder, replay: Replay, failures_dir: Path, scratch: Path, shrink: bool) -> None:
        self.builder = builder
        self.replay = replay
        self.failures_dir = failures_dir
        self.scratch = scratch
        self.shrink = shrink
        self.report = SimulationReport()

    def build(self, spec: DiffSpec) -> dict[str, Any]:
        scenario = SelectorScenario(spec.scenario)
        case = self.builder.build(spec.id, list(spec.mutations), scenario, spec.description)
        case["source"]["seed"] = spec.seed
        case["source"]["index"] = spec.index
        return case

    def check(self, case: dict[str, Any]) -> dict[str, Any]:
        path = self.scratch / "case.json"
        path.write_text(json.dumps(case))
        return self.replay.run_case(Case(path))

    def run_one(self, spec: DiffSpec) -> dict[str, Any] | None:
        try:
            case = self.build(spec)
        except (RuntimeError, OSError, ValueError) as error:
            self.report.add_error(spec, f"{type(error).__name__}: {str(error)[:400]}")
            return None
        result = self.check(case)
        self.report.add(spec, result)
        if result["clean"]:
            return result
        self.write_failure(case)
        if self.shrink and len(spec.mutations) > 1:
            shrunk = Shrinker(self).shrink(spec, case, result)
            if shrunk is not None:
                self.write_failure(shrunk)
        return result

    def write_failure(self, case: dict[str, Any]) -> Path:
        self.failures_dir.mkdir(parents=True, exist_ok=True)
        path = self.failures_dir / f"{case['id']}.json"
        replace_file(path, json.dumps(case, indent=4) + "\n")
        return path


def select(specs: list[DiffSpec], args: argparse.Namespace) -> list[DiffSpec]:
    if args.only:
        specs = [spec for spec in specs if args.only in spec.id]
    if args.sample is not None:
        specs = sorted(random.Random(args.seed).sample(specs, min(args.sample, len(specs))), key=lambda spec: spec.id)
    shard, shards = (int(part) for part in args.shard.split("/"))
    return [spec for index, spec in enumerate(specs) if index % shards == shard]


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workdir", type=Path, required=True, help="holds the scratch worktree and caches")
    parser.add_argument("--base", default="HEAD", help="the commit every diff starts from (default: HEAD)")
    parser.add_argument(
        "--trust-revision",
        action="append",
        default=[],
        type=full_sha,
        metavar="SHA",
        help=f"run the base although it is not on {REPO}'s master; read its diff first. Repeat for more",
    )
    policy = parser.add_mutually_exclusive_group(required=True)
    policy.add_argument("--config", type=Path, help="a full policy file (TOML)")
    policy.add_argument("--model", type=Path, help="a model built by tools/postmono-posthog (JSON)")
    parser.add_argument(
        "--failures",
        type=Path,
        required=True,
        help="where failing cases are written, such as postmono/oracle/ in the corpus checkout",
    )
    parser.add_argument("--report", type=Path, help="write every diff's spec and outcome as JSON lines")
    parser.add_argument("--shard", default="0/1", help="k/n: run every n-th diff starting at k")
    parser.add_argument("--seed", type=int, default=0, help="the seed for --sample and for generated diffs")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    targeted = commands.add_parser("targeted", help="one case per rule, boundary and product file kind")
    add_common_arguments(targeted)
    targeted.add_argument("--only", help="run only diffs whose id contains this text")
    targeted.add_argument("--sample", type=int, help="run a seeded sample of this many diffs")
    mixed = commands.add_parser("mixed", help="seeded multi-file diffs, stratified by kind of file")
    add_common_arguments(mixed)
    mixed.add_argument("--budget", type=int, default=10_000, help="how many diffs to generate (default: 10000)")
    mixed.add_argument("--start", type=int, default=0, help="the first diff index, to resume a run")
    mixed.add_argument(
        "--shape",
        choices=["realistic", "strata"],
        default="realistic",
        help="realistic: sized and shaped like recent backend PRs (default); strata: weights rare kinds of file",
    )
    args = parser.parse_args()

    base = run(["git", "rev-parse", args.base], cwd=REPO_ROOT).strip()
    policy = args.model or args.config
    stages = [stage["name"] for stage in load_policy(policy)["stages"]]
    workdir = args.workdir.expanduser().resolve()
    builder = CaseBuilder(workdir, base, stages, args.trust_revision)
    replay = Replay(policy, Candidate(DEFAULT_CANDIDATE))
    tree = BaseTree.load(builder)
    if args.command == "targeted":
        specs = select(TargetedCases(tree, policy).specs(), args)
    else:
        if args.shape == "realistic":
            diffs = RealisticDiffs(tree, FileStrata(tree), args.seed, StartRule.load(policy))
        else:
            diffs = MixedDiffs(tree, FileStrata(tree), args.seed)
        shard, shards = (int(part) for part in args.shard.split("/"))
        indexes = range(args.start, args.start + args.budget)
        specs = [diffs.spec(index) for index in indexes if index % shards == shard]
    sys.stdout.write(f"{len(specs)} diffs from {base[:12]}\n")
    with tempfile.TemporaryDirectory(prefix="postmono-sim-") as scratch:
        runner = SimulationRunner(builder, replay, args.failures, Path(scratch), shrink=args.command == "mixed")
        report_file = args.report.open("w") if args.report else None
        for spec in specs:
            started = time.monotonic()
            result = runner.run_one(spec)
            if report_file is not None:
                outcome = "oracle_error" if result is None else ("clean" if result["clean"] else "failed")
                seconds = round(time.monotonic() - started)
                line = {**spec.as_json(), "base": base, "hoglint_digest": tree.hoglint_digest}
                report_file.write(json.dumps({**line, "outcome": outcome, "seconds": seconds}) + "\n")
                report_file.flush()
        if report_file is not None:
            report_file.close()
    sys.stdout.write("\n".join(runner.report.lines()) + "\n")
    clean = not runner.report.failures and not runner.report.errors
    sys.exit(0 if clean else 1)


if __name__ == "__main__":
    main()
