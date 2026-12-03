# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Records a past Backend CI run on Depot as a replay case.

For each run it reads what turbo-discover.js printed (`Result: {...}`), the selector artifact, the sharding snapshot,
the jobs the run started, and the PR's labels at the time. It then checks out the run's merge commit and runs
turbo-discover.js from that revision on the recorded inputs. When the output equals the recorded matrix,
django_shards, run_legacy and selection, the case is `original`; otherwise it is `rebuilt` and lists the fields
that differ.

The old side of the case is what the run started, job guards included: the product matrix when its jobs ran, and
each Django variant that had a job. The new side's evidence comes from the same revision: Hoglint's answer as
turbo-discover.js closed it, the selector artifact in PostMono's selector format, and the schema reach.

Needs the `depot` and `gh` CLIs, node, uv, and a turbo binary. The checkout is a detached worktree in --workdir.
Recorded cases are kept outside the repo; replay.py reads them with a second --cases.

    uv run --no-project tools/postmono-replay/record.py --workdir ~/.cache/postmono-record \\
        --out <recorded runs> <depot-run-id> [...]
"""

import os
import re
import sys
import json
import shutil
import zipfile
import argparse
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO = "PostHog/posthog"
WORKFLOW = "ci-backend.yml"
DISCOVER = "turbo-discover.js"
SELF_CHECK_FIELDS = ("matrix", "run_legacy", "run_legacy_reason", "django_shards", "selection")
DURATION_FILES = (".test_durations", ".test_durations.core", ".test_durations.temporal", "events-schema-prune.json")
SCHEMA_TRIGGERS = ("frontend/src/queries/schema.json", "posthog/schema.py", "posthog/schema_enums.py")
LINKS_READER = REPO_ROOT / ".github" / "scripts" / "postmono_links.py"
# The directories whose tracked symlinks turbo-discover.js follows (linksToChangedFiles).
LINKED_DIRECTORIES = ("products/",)
PRODUCT_PACKAGE_PREFIX = "@posthog/products-"
DJANGO_VARIANT_FILES = {
    "core": "core_files",
    "temporal": "temporal_files",
    "poe": "poe_files",
    "compat": "compat_files",
}

# Runs the real uv, then keeps hoglint's --out and --map answers, which turbo-discover.js deletes with its temp dir.
UV_SHIM = """#!/bin/bash
"{uv}" "$@"
status=$?
prev=""
for arg in "$@"; do
  [[ "$prev" == "--out" ]] && cp "$arg" "$RECORD_CAPTURE_DIR/watched.json"
  [[ "$prev" == "--map" ]] && cp "$arg" "$RECORD_CAPTURE_DIR/map.json"
  prev="$arg"
done
exit $status
"""

# Pins "now" to the run's start, so date-bound rules such as quarantine expiry read as they did in CI.
FIXED_DATE = """
const fixed = Date.parse(process.env.RECORD_NOW)
const RealDate = Date
global.Date = class extends RealDate {
    constructor(...args) { super(...(args.length ? args : [fixed])) }
    static now() { return fixed }
}
"""

# Closes Hoglint's watched sets and builds the product graph with the revision's own turbo-discover.js code.
GRAPH_SCRIPT = """
const fs = require('fs')
const path = require('path')
const discover = require(path.resolve('.github/scripts/turbo-discover.js'))
const [watchedFile, mapFile] = process.argv.slice(1)
const fileMap = JSON.parse(fs.readFileSync(mapFile, 'utf-8'))
const watched = discover.closeWatchedSets(discover.parseWatchedAnswer(fs.readFileSync(watchedFile, 'utf-8')), fileMap)
const graph = discover.productGraphFromImportMap(fileMap)
process.stdout.write(JSON.stringify({
    status: watched.status,
    isolated: [...watched.isolated],
    watched: Object.fromEntries([...watched.watched].map(([unit, files]) => [unit, [...files]])),
    imports: Object.fromEntries(graph),
}))
"""

SCHEMA_SCRIPT = """
const path = require('path')
const { analyzeSchemaImpact } = require(path.resolve('.github/scripts/schema-impact.js'))
process.stdout.write(JSON.stringify(analyzeSchemaImpact({ scmBase: process.argv[1] })))
"""


def run(command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{' '.join(command[:4])} failed: {result.stderr.strip()[:500]}")
    return result.stdout


class RecordError(Exception):
    pass


@dataclass(frozen=True)
class Job:
    job_id: str
    key: str
    name: str
    status: str

    def started(self) -> bool:
        return self.status not in ("skipped", "queued")


class DepotRun:
    """One Depot CI run of the backend workflow: its jobs, the discover job's log and its artifacts."""

    def __init__(self, run_id: str, created_at: str, jobs: list[Job]) -> None:
        self.run_id = run_id
        self.created_at = created_at
        self.jobs = jobs

    @classmethod
    def fetch(cls, run_id: str) -> "DepotRun":
        status = json.loads(run(["depot", "ci", "status", run_id, "-o", "json"]))
        for workflow in status.get("workflows", []):
            if workflow.get("workflow_path") != WORKFLOW:
                continue
            jobs = [
                Job(job["job_id"], job["job_key"], job.get("job_display_name", ""), job["status"])
                for job in workflow["jobs"]
            ]
            shown = json.loads(run(["depot", "ci", "run", "show", run_id, "-o", "json"]))
            return cls(run_id, shown.get("created_at", ""), jobs)
        raise RecordError(f"run {run_id} has no {WORKFLOW} workflow")

    def job(self, key: str) -> Job:
        for job in self.jobs:
            if job.key == f"{WORKFLOW}:{key}":
                return job
        raise RecordError(f"run {self.run_id} has no {key} job")

    def jobs_named(self, prefix: str) -> list[Job]:
        return [job for job in self.jobs if job.key.startswith(f"{WORKFLOW}:{prefix}")]

    def log(self, key: str) -> str:
        return run(["depot", "ci", "logs", self.job(key).job_id])

    def download(self, name: str, directory: Path) -> Path | None:
        listing = json.loads(run(["depot", "ci", "artifacts", "list", self.run_id, "-o", "json"]))
        found = [item for item in listing.get("artifacts", []) if item["name"] == name]
        if not found:
            return None
        newest = max(found, key=lambda item: item["attempt"])
        directory.mkdir(parents=True, exist_ok=True)
        archive = directory / f"{name}.zip"
        archive.unlink(missing_ok=True)
        run(["depot", "ci", "artifacts", "download", newest["artifact_id"], "--output-file", str(archive)])
        with zipfile.ZipFile(archive) as opened:
            opened.extractall(directory / name)
        return directory / name


class DiscoverLog:
    """What the discover job printed: the result JSON on stdout and its decisions on stderr."""

    def __init__(self, text: str) -> None:
        self.text = text
        results = [line[len("Result: ") :] for line in text.splitlines() if line.startswith("Result: ")]
        if not results:
            raise RecordError("the discover log has no Result line")
        self.result: dict[str, Any] = json.loads(results[-1])
        self.telemetry: dict[str, Any] = self.result["telemetry"]

    def dropped(self, label: str) -> list[str]:
        """The names a `<label>: a,b — dropped N product(s)` line lists."""
        match = re.search(rf"^{re.escape(label)}: (\S+) — dropped", self.text, re.MULTILINE)
        return match.group(1).split(",") if match else []


class ChangesLog:
    """The paths filters of the `changes` job, which set LEGACY_CHANGED and SCHEMA_CHANGED for turbo-discover.js."""

    def __init__(self, text: str) -> None:
        self.filters = dict(re.findall(r"Filter (\w+) = (true|false)", text))

    def flag(self, name: str) -> bool:
        if name not in self.filters:
            raise RecordError(f"the changes log does not show the {name} filter")
        return self.filters[name] == "true"


class PullRequestLabels:
    def at(self, number: int, when: str) -> list[str]:
        """The labels the PR carried at `when`, replayed from its timeline."""
        pages = run(["gh", "api", "--paginate", "--slurp", f"repos/{REPO}/issues/{number}/timeline"])
        labels: set[str] = set()
        for page in json.loads(pages):
            for event in page:
                if event.get("created_at", "") > when or event.get("event") not in ("labeled", "unlabeled"):
                    continue
                name = event["label"]["name"]
                if event["event"] == "labeled":
                    labels.add(name)
                else:
                    labels.discard(name)
        return sorted(labels)


class Checkout:
    """A detached worktree of this repo at the run's merge commit, reused across runs."""

    def __init__(self, workdir: Path) -> None:
        self.path = workdir / "wt"

    def at(self, sha: str) -> None:
        # Fetching by SHA without --depth: a depth would mark the shared object store shallow for every worktree.
        run(["git", "fetch", "--no-tags", "origin", sha], cwd=REPO_ROOT)
        if not self.path.exists():
            run(["git", "worktree", "add", "--detach", str(self.path), sha], cwd=REPO_ROOT)
        else:
            run(["git", "checkout", "--force", "--detach", sha], cwd=self.path)
        for name in DURATION_FILES:
            (self.path / name).unlink(missing_ok=True)

    def diff(self, base: str, head: str) -> list[str]:
        output = run(["git", "diff", "--name-status", "--no-renames", "-z", base, head], cwd=self.path)
        fields = [item for item in output.split("\0") if item]
        return [f"{status}\t{file}" for status, file in zip(fields[0::2], fields[1::2])]

    def units(self) -> list[str]:
        output = run(["git", "ls-tree", "-d", "--name-only", "HEAD", "products/"], cwd=self.path)
        return sorted(Path(line).name for line in output.splitlines())

    def package_dirs(self) -> dict[str, str]:
        """Turbo's dashed product names, mapped to their directory under products/."""
        names: dict[str, str] = {}
        for manifest in sorted((self.path / "products").glob("*/package.json")):
            name = json.loads(manifest.read_text()).get("name", "")
            if name.startswith(PRODUCT_PACKAGE_PREFIX):
                names[name[len(PRODUCT_PACKAGE_PREFIX) :]] = manifest.parent.name
        return names


class RunFacts:
    """The run's inputs to turbo-discover.js and to the stage, as the run's records show them."""

    def __init__(self, depot: DepotRun, discover: DiscoverLog, changes: ChangesLog, labels: list[str]) -> None:
        telemetry = discover.telemetry
        self.event = telemetry["event_type"]
        self.sha = telemetry["sha"]
        self.branch = telemetry.get("branch") or ""
        self.pr = telemetry.get("pr_number")
        self.draft = bool(telemetry.get("pr_draft"))
        self.merge_queue = bool(telemetry.get("merge_queue"))
        self.labels = labels
        self.kill_switch = telemetry.get("skip_reason") == "disabled"
        self.full_pass = bool(telemetry.get("full_run_already_passed"))
        self.rearmed = bool(telemetry.get("rearmed_by_queue_kick"))
        self.legacy_changed = self.event != "pull_request" or changes.flag("legacy")
        self.schema_changed = self.event != "pull_request" or changes.flag("schema")
        self.skip_product_tests = discover.dropped("SKIP_PRODUCT_TESTS")
        self.quarantined = discover.dropped("Quarantined products (mode: skip)")
        self.created_at = depot.created_at
        self.run_id = depot.run_id

    def is_pull_request(self) -> bool:
        return self.event == "pull_request"

    def base(self) -> str:
        return f"{self.sha}^1" if self.is_pull_request() else ""

    def selection_applies(self) -> bool:
        return self.is_pull_request() and not self.merge_queue and "run-ci-backend" not in self.labels

    def stage(self) -> str:
        if not self.is_pull_request():
            return "master"
        if self.merge_queue:
            return "queue"
        if "run-ci-backend" in self.labels:
            return "forced"
        if self.draft:
            return "draft"
        if self.kill_switch:
            return "unnarrowed"
        if self.rearmed:
            return "recovery"
        return "ready"

    def stage_source(self) -> str:
        if self.merge_queue:
            return "trunk-merge"
        return self.event


class Reproduction:
    """Runs the revision's turbo-discover.js on the run's recorded inputs and keeps Hoglint's answer."""

    def __init__(self, workdir: Path, checkout: Checkout) -> None:
        self.workdir = workdir
        self.checkout = checkout
        self.capture = workdir / "capture"
        self.shims = workdir / "shims"

    def _prepare(self) -> None:
        shutil.rmtree(self.capture, ignore_errors=True)
        self.capture.mkdir(parents=True)
        self.shims.mkdir(parents=True, exist_ok=True)
        uv = shutil.which("uv", path=os.environ["PATH"].replace(f"{self.shims}:", ""))
        if uv is None:
            raise RecordError("uv is not on PATH")
        shim = self.shims / "uv"
        shim.write_text(UV_SHIM.format(uv=uv))
        shim.chmod(0o755)
        (self.workdir / "fixed-date.js").write_text(FIXED_DATE)

    def _env(self, facts: RunFacts, selection: Path | None) -> dict[str, str]:
        event_file = self.capture / "event.json"
        event_file.write_text(
            json.dumps({"pull_request": {"number": facts.pr, "draft": facts.draft}} if facts.pr else {})
        )
        env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
        env.update(
            {
                "PATH": f"{self.shims}:{env['PATH']}",
                "RECORD_CAPTURE_DIR": str(self.capture),
                "RECORD_NOW": facts.created_at,
                "GITHUB_EVENT_NAME": facts.event,
                "GITHUB_EVENT_PATH": str(event_file),
                "GITHUB_HEAD_REF": facts.branch if facts.is_pull_request() else "",
                "GITHUB_REF_NAME": facts.branch,
                "GITHUB_SHA": facts.sha,
                "GITHUB_RUN_ID": "",
                "SELECTION_APPLIES": str(facts.selection_applies()).lower(),
                "TURBO_SCM_BASE": facts.base(),
                "TURBO_SCM_HEAD": facts.sha if facts.is_pull_request() else "",
                "LEGACY_CHANGED": str(facts.legacy_changed).lower(),
                "SCHEMA_CHANGED": str(facts.schema_changed).lower(),
                "SELECTION_JSON": str(selection) if selection else "",
                "SELECTION_DISABLED": str(facts.kill_switch).lower(),
                "PR_DRAFT": str(facts.draft).lower() if facts.is_pull_request() else "",
                "FULL_RUN_ALREADY_PASSED": str(facts.full_pass).lower(),
                "QUEUE_KICK_REARMED": str(facts.rearmed).lower(),
                "RUN_NEW_EVENTS_SCHEMA": str("test-new-events-schema" in facts.labels).lower(),
                "SKIP_PRODUCT_TESTS": ",".join(facts.skip_product_tests),
            }
        )
        return env

    def run(self, facts: RunFacts, selection: Path | None, durations: Path | None) -> dict[str, Any]:
        self._prepare()
        if durations is not None:
            for name in DURATION_FILES:
                if (durations / name).exists():
                    shutil.copy(durations / name, self.checkout.path / name)
        command = ["nice", "-n", "10", "node", "-r", str(self.workdir / "fixed-date.js"), f".github/scripts/{DISCOVER}"]
        output = run(command, cwd=self.checkout.path, env=self._env(facts, selection))
        return json.loads(output)

    def hoglint_answer(self) -> tuple[Path, Path]:
        """Hoglint's answer from the reproduction, or from a run of its own when turbo-discover.js needed none."""
        watched, imports = self.capture / "watched.json", self.capture / "map.json"
        if not (watched.exists() and imports.exists()):
            if not (self.checkout.path / ".github/scripts/hoglint_run.py").exists():
                raise RecordError("the revision predates hoglint_run.py, so it has no Hoglint answer to record")
            env = {key: value for key, value in os.environ.items() if key != "VIRTUAL_ENV"}
            command = ["uv", "run", "--no-project", ".github/scripts/hoglint_run.py", "watched", "--level", "isolated"]
            run([*command, "--out", str(watched), "--map", str(imports)], cwd=self.checkout.path, env=env)
        return watched, imports


def touches(file: str, target: str) -> bool:
    return file == target or file.startswith(f"{target}/") or target.startswith(f"{file}/")


def trim_links(evidence: dict[str, Any], changed: list[str]) -> dict[str, Any]:
    """Keeps the pairs that can reach a changed path, by the rule PostMono applies to them, so a case stays small."""
    pairs = [pair for pair in evidence["links"] if any(touches(file, pair["target"]) for file in changed)]
    return {**evidence, "links": pairs}


def linked_paths(evidence: dict[str, Any], changed: list[str]) -> set[str]:
    """The paths at the links where PostMono places the changed paths: the link plus the part under its target."""
    paths: set[str] = set()
    for pair in evidence["links"]:
        link, target = pair["link"], pair["target"]
        for file in changed:
            if file.startswith(f"{target}/"):
                paths.add(link + file[len(target) :])
            elif touches(file, target):
                paths.add(link)
    return paths


class EvidenceBuilder:
    """Writes the run's evidence in PostMono's formats, trimmed to what the diff can touch."""

    def __init__(self, checkout: Checkout, package_dirs: dict[str, str]) -> None:
        self.checkout = checkout
        self.package_dirs = package_dirs

    def unit_name(self, product: str) -> str:
        return self.package_dirs.get(product, product.replace("-", "_"))

    def graph(self, watched_file: Path, map_file: Path, changed: list[str], links: dict[str, Any]) -> dict[str, Any]:
        """The graph evidence, with each watched list trimmed to the changed paths and the paths at links they reach.

        A watched path at a link makes a change to the link's target a contract change, so the trim keeps it.
        """
        kept = set(changed) | linked_paths(links, changed)
        output = run(["node", "-e", GRAPH_SCRIPT, str(watched_file), str(map_file)], cwd=self.checkout.path)
        answer = json.loads(output)
        isolated = set(answer["isolated"])
        units = {
            unit: {"isolated": unit in isolated, "watched": sorted(set(files) & kept)}
            for unit, files in sorted(answer["watched"].items())
        }
        return {
            "format": 1,
            "complete": answer["status"] == "ok",
            "covers": ["**/*.py"],
            "units": units,
            "imports": {unit: deps for unit, deps in sorted(answer["imports"].items()) if deps},
        }

    def selector(
        self, selection: dict[str, Any] | None, changed: list[str], kill_switch: bool = False
    ) -> dict[str, Any] | None:
        """The selector artifact as the snob wrapper will write it. None when the selector did not run."""
        if kill_switch:
            return {"format": 1, "status": "disabled", "reason": "kill switch"}
        if selection is None:
            return None
        # turbo-discover.js runs the selector on a diff with no Python file too, and reads its answer there as it does
        # anywhere else. PostMono reads not_run as a trusted empty answer that sees every cascade, so the wrapper writes
        # it only when the selector gave exactly that. Missing durations keep any diff full even after a full pass, so
        # they write failed first. On a diff with no Python file, a failed Snob run writes failed too, since it keeps a
        # product cascade full after a full pass. A full-run request is an answer that turbo-discover.js waives after a
        # full pass, so it stays an ok artifact with its full_run reasons. The selector can name tests without a
        # Python file in the diff, such as the sibling test of a changed snapshot, and that answer stays ok too.
        if not float(selection.get("durations", {}).get("total_seconds") or 0) > 0:
            return {"format": 1, "status": "failed", "reason": "no test durations"}
        sees_cascades = selection.get("snob", {}).get("status") == "ok"
        full_run = sorted(selection.get("ast", {}).get("full_run_reasons", []))
        combined = selection.get("combined", {})
        segments = combined.get("segments", {})
        names_tests = any(segments.values()) or bool(combined.get("products"))
        if not any(file.endswith(".py") for file in changed):
            if not sees_cascades:
                return {"format": 1, "status": "failed", "reason": "Snob failed"}
            if not full_run and not names_tests:
                return {"format": 1, "status": "not_run", "reason": "no Python file in the diff"}
        return {
            "format": 1,
            "status": "ok",
            "reason": "",
            "full_run": full_run,
            "sees_cascades": sees_cascades,
            "subset": {variant: sorted(segments[variant]) for variant in DJANGO_VARIANT_FILES if segments.get(variant)},
            "units": sorted(combined.get("products", [])),
        }

    def links(self, changed: list[str]) -> dict[str, Any]:
        """The links evidence of the checkout, trimmed to the pairs whose target a changed path touches."""
        if not LINKS_READER.exists():
            raise RecordError(f"{LINKS_READER.relative_to(REPO_ROOT)} is missing, so no links evidence can be written")
        out = self.checkout.path.parent / "links.json"
        command = ["uv", "run", "--no-project", str(LINKS_READER), "--root", str(self.checkout.path), "--out", str(out)]
        run([*command, *(f"--under={directory}" for directory in LINKED_DIRECTORIES)], cwd=self.checkout.path)
        return trim_links(json.loads(out.read_text()), changed)

    def schema_reach(self, base: str) -> dict[str, Any]:
        impact = json.loads(run(["node", "-e", SCHEMA_SCRIPT, base], cwd=self.checkout.path))
        if impact["kind"] == "fallback":
            return {"format": 1, "complete": False, "targets": []}
        products = [*impact.get("affectedProducts", []), *impact.get("wildcardProducts", [])]
        return {"format": 1, "complete": True, "targets": sorted({"django", *map(self.unit_name, products)})}


class OldSide:
    """What the run started: the product matrix when its jobs ran, and each Django variant that had a job."""

    def __init__(self, depot: DepotRun, result: dict[str, Any], package_dirs: dict[str, str]) -> None:
        self.depot = depot
        self.result = result
        self.package_dirs = package_dirs

    def units(self) -> list[str]:
        if not any(job.started() for job in self.depot.jobs_named("turbo-tests:")):
            return []
        products = set()
        for entry in self.result["matrix"]:
            for leg in entry.get("legs", [entry]):
                products.update(
                    re.findall(rf"--filter={re.escape(PRODUCT_PACKAGE_PREFIX)}(\S+)", leg.get("filters", ""))
                )
        return sorted(self.package_dirs.get(product, product.replace("-", "_")) for product in products)

    def variant_of(self, job_name: str) -> str | None:
        """The PostMono variant a Django job runs. The events_json rows belong to the scheduler, not to a variant."""
        if "json-targets" in job_name:
            return None
        if job_name.startswith("Django tests – Temporal"):
            return "temporal"
        if " compat " in job_name:
            return "compat"
        # The job name says "persons-on-events off" for the legacy-mode leg, which is the poe variant.
        if "persons-on-events off" in job_name:
            return "poe"
        return "core"

    def django(self) -> dict[str, Any]:
        selection = self.result["selection"]
        variants: dict[str, Any] = {}
        for job in self.depot.jobs_named("django:"):
            variant = self.variant_of(job.name)
            if variant is None or not job.started():
                continue
            if selection.get("mode") == "selected":
                variants[variant] = sorted(selection.get(DJANGO_VARIANT_FILES[variant], "").split())
            else:
                variants[variant] = "full"
        return variants

    def as_case(self) -> dict[str, Any]:
        old: dict[str, Any] = {"units": self.units()}
        django = self.django()
        if django:
            old["suites"] = {"django": django}
        return old


class Recorder:
    def __init__(self, workdir: Path, out: Path) -> None:
        self.workdir = workdir
        self.out = out
        self.checkout = Checkout(workdir)
        self.reproduction = Reproduction(workdir, self.checkout)

    def record(self, run_id: str) -> Path:
        depot = DepotRun.fetch(run_id)
        discover = DiscoverLog(depot.log("turbo-discover"))
        changes = ChangesLog(depot.log("changes"))
        telemetry = discover.telemetry
        labels = PullRequestLabels().at(telemetry["pr_number"], depot.created_at) if telemetry.get("pr_number") else []
        facts = RunFacts(depot, discover, changes, labels)
        artifacts = self.workdir / "artifacts" / run_id
        selection_dir = depot.download("select-tests-output", artifacts)
        durations = depot.download("test-durations-plan", artifacts)
        selection_file = selection_dir / "selection.json" if selection_dir else None

        self.checkout.at(facts.sha)
        reproduced = self.reproduction.run(facts, selection_file, durations)
        differs = [field for field in SELF_CHECK_FIELDS if reproduced.get(field) != discover.result.get(field)]

        package_dirs = self.checkout.package_dirs()
        evidence = EvidenceBuilder(self.checkout, package_dirs)
        diff = self.checkout.diff(facts.base(), facts.sha) if facts.is_pull_request() else []
        changed = [line.split("\t", 1)[1] for line in diff]
        watched_file, map_file = self.reproduction.hoglint_answer()
        links = evidence.links(changed)
        files: dict[str, Any] = {"hoglint-evidence.json": evidence.graph(watched_file, map_file, changed, links)}
        selection = json.loads(selection_file.read_text()) if selection_file else None
        selector = evidence.selector(selection, changed, kill_switch=facts.kill_switch)
        if selector is not None:
            files["selection.postmono.json"] = selector
        if any(file in SCHEMA_TRIGGERS for file in changed):
            files["schema-impact.json"] = evidence.schema_reach(facts.base())
        files["links.json"] = links

        skips = {evidence.unit_name(name): "SKIP_PRODUCT_TESTS" for name in facts.skip_product_tests}
        skips.update({evidence.unit_name(name): "quarantined" for name in facts.quarantined})
        stage = facts.stage()
        case = {
            "id": f"{stage}_pr{facts.pr}_{run_id}" if facts.pr else f"{stage}_{run_id}",
            "tier": "rebuilt" if differs else "original",
            "description": self._describe(stage, facts, discover.result),
            "source": {
                "depot_run": run_id,
                "created_at": depot.created_at,
                "merge_sha": facts.sha,
                "pull_request": facts.pr,
                "self_check": {"reproduced": not differs, "differs": differs},
            },
            "units": self.checkout.units(),
            "diff": diff,
            "facts": {
                "stage": stage,
                "full_pass": facts.full_pass,
                "skips": skips,
                "stage_source": facts.stage_source(),
                "recorded": {
                    "event": facts.event,
                    "head": facts.branch,
                    "draft": facts.draft,
                    "labels": facts.labels,
                    "kill_switch": facts.kill_switch,
                    "history": "full pass" if facts.full_pass else "no full pass",
                    "rearmed_by_queue_kick": facts.rearmed,
                },
            },
            "evidence": files,
            "old": {stage: OldSide(depot, discover.result, package_dirs).as_case()},
        }
        self.out.mkdir(parents=True, exist_ok=True)
        path = self.out / f"{case['id']}.json"
        path.write_text(json.dumps(case, indent=4) + "\n")
        shutil.rmtree(artifacts, ignore_errors=True)
        return path

    def _describe(self, stage: str, facts: RunFacts, result: dict[str, Any]) -> str:
        mode = result["selection"].get("mode") or "no selection"
        reason = result.get("run_legacy_reason") or "no Django"
        subject = f"PR #{facts.pr}" if facts.pr else facts.event
        return f"Recorded {stage} run of {subject}: Django {reason}, selection mode {mode}."


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", help="Depot CI run ids of the backend workflow")
    parser.add_argument("--workdir", type=Path, required=True, help="holds the worktree, shims and downloads")
    parser.add_argument("--out", type=Path, required=True, help="the directory the case files go to")
    args = parser.parse_args()
    recorder = Recorder(args.workdir.expanduser().resolve(), args.out)
    failed = False
    for run_id in args.runs:
        try:
            path = recorder.record(run_id)
        except (RecordError, RuntimeError) as error:
            failed = True
            sys.stderr.write(f"{run_id}: {error}\n")
            continue
        case = json.loads(path.read_text())
        sys.stdout.write(f"{run_id}: {case['tier']} -> {path}\n")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
