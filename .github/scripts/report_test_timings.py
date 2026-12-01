#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "defusedxml~=0.7",
#   "opentelemetry-api~=1.27",
#   "opentelemetry-sdk~=1.27",
#   "opentelemetry-exporter-otlp-proto-http~=1.27",
#   "owners-yaml",
# ]
#
# [tool.uv.sources]
# owners-yaml = { path = "../../packages/owners-yaml" }
# ///
"""Emit OTLP traces from CI JUnit XML artifacts.

Reads the JUnit artifacts downloaded by the workflow (`junit-results-backend-*`,
`junit-results-frontend-*`, and `product-junit-results-*`) and emits one trace
per job (shard) shaped:

    <workflow> / <job>               (root, one trace per job)
    ├── <runner-specific test id>    (test)
    └── ...

Trace ID is deterministic per (run_id, run_attempt, job) so each job in each
workflow attempt gets its own trace. Failures and errors mark spans
Status.ERROR.

On a re-run attempt (GITHUB_RUN_ATTEMPT > 1) only the artifacts that attempt
uploaded (suffixed `-attempt<N>` by the workflow) are emitted, so shards the
attempt did not re-execute are never re-reported under the new attempt. Passes
of tests that failed in an earlier attempt of the same job are kept regardless
of duration: one commit failing then passing is the same-commit recovery proof
the flaky-test queue (engineering_analytics) classifies on.

This script must NEVER fail the workflow: any unexpected error is logged and
the process exits 0. The workflow job is also `continue-on-error: true` as a
second belt for setup and artifact-download failures.
"""

from __future__ import annotations

import os
import re
import sys
import json
import math
import hashlib
import logging
import secrets
import argparse
import posixpath
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal

import defusedxml.ElementTree as ET  # XXE-safe stdlib drop-in
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.trace import Status, StatusCode
from owners_yaml import OwnersResolver, first_team_owner

logger = logging.getLogger("report_test_timings")


def find_repo_root(path: Path) -> Path:
    """Find the checkout root without depending on this script's directory depth."""
    for parent in path.resolve().parents:
        if (parent / "owners.yaml").is_file() and (parent / ".github").is_dir():
            return parent
    raise RuntimeError(f"Could not find the repository root from {path}")


REPO_ROOT = find_repo_root(Path(__file__))
DEFAULT_OTLP_ENDPOINT = "https://us.i.posthog.com/i/v1/traces"
Runner = Literal["pytest", "jest"]

DEFAULT_RUNNER: Runner = "pytest"
SERVICE_NAMES: dict[Runner, str] = {"pytest": "ci-backend", "jest": "ci-frontend"}
SUITE_SERVICE_NAMES: dict[str, str] = {"nodejs": "ci-nodejs", "replay-shared": "ci-frontend"}
INSTRUMENTATION_NAME = "posthog-ci-test-timings"
INSTRUMENTATION_VERSION = "0.1.0"
JEST_QUARANTINE_SIGNAL_GLOB = "posthog-jest-quarantine-*.jsonl"
MAX_QUARANTINE_SIGNAL_BYTES = 10 * 1024 * 1024
# The xfail reason the pytest quarantine adapter writes. This standalone script cannot import
# QUARANTINE_REASON_PREFIX from tools/hogli-commands/hogli_commands/quarantine/core.py, so the
# test of this script fails when the two differ.
QUARANTINE_XFAIL_REASON_PREFIX = "quarantined until "
# ~150 KB serialized at this size — well under capture-logs' 2 MiB body limit.
SPAN_BATCH_SIZE = 1000


@dataclass(frozen=True)
class TestCase:
    nodeid: str
    classname: str
    name: str
    duration_seconds: float
    start: datetime
    end: datetime
    outcome: str  # passed | failed | error | skipped | xfailed | rerun_passed
    attempts: int  # 1 + number of pytest-rerunfailures retries before final outcome
    file: str  # normalized repo-relative test file; '' when no checked-in file can be found
    file_source: Literal["junit", "inferred", "missing"]
    selector: str  # runnable runner-specific selector; '' when the file cannot be found
    runner_name: str = ""  # GitHub runner that executed the test, not the trace-export job's runner


@dataclass(frozen=True)
class ArtifactInfo:
    path: Path
    suite: str
    segment: str
    group: int | None
    total: int | None
    # Which workflow run attempt uploaded the artifact (from the `-attempt<N>` name suffix); 1
    # when unsuffixed, i.e. every artifact predating re-run-aware uploads.
    attempt: int = 1
    # True when the JUnit files sat directly in the download root (download-artifact extracts a
    # single matching artifact without a per-artifact subdirectory), so suite/segment/group came
    # from the meaningless download dir name and should be recovered from the JUnit filename.
    flat: bool = False


@dataclass(frozen=True)
class Shard:
    info: ArtifactInfo
    junit_filename: str
    start: datetime
    end: datetime
    testcase_seconds: float
    overhead_seconds: float
    tests: list[TestCase]
    # Wall-clock seconds from `<testsuite timestamp>` to the first test's logstart, as
    # reported by the `posthog-junit-timings` pytest plugin. Captures the shared
    # pre-first-test overhead (imports, collection, session/package fixture setup) so
    # the trace exporter can emit it as its own span instead of letting it visually
    # collapse into the first test. Zero when the plugin didn't run (external shards).
    setup_seconds: float = 0.0
    # Per-testsuite (per test file for jest) launch+teardown seconds: suite wall time
    # minus that file's testcase durations, one entry per testsuite in XML order. Module
    # load, setupFilesAfterEnv, worker boot, per-file teardown — wall time no test is
    # billed for. Works in both serial and parallel layouts.
    file_launch_seconds: list[float] | None = None


# ---------- artifact directory parsing ----------


def split_artifact_name(name_parts: list[str]) -> tuple[str, str]:
    if not name_parts:
        return "", ""
    if name_parts[0] in ("backend", "frontend", "nodejs") and len(name_parts) > 1:
        return name_parts[0], "-".join(name_parts[1:])
    return "-".join(name_parts), "-".join(name_parts)


_ATTEMPT_SUFFIX = re.compile(r"-attempt(\d+)$")


def split_attempt_suffix(artifact_dir_name: str) -> tuple[str, int]:
    """`junit-results-backend-core-29-attempt2` → ("junit-results-backend-core-29", 2).

    Re-run shards upload under an attempt-suffixed name so attempt 1's artifact survives
    (a same-name upload in a later attempt silently supersedes the earlier artifact).
    """
    match = _ATTEMPT_SUFFIX.search(artifact_dir_name)
    if match is None:
        return artifact_dir_name, 1
    return artifact_dir_name[: match.start()], int(match.group(1))


def derive_suite_segment_and_group(artifact_dir_name: str) -> tuple[str, str, int | None]:
    """Parse `junit-results-backend-core-29` → ("backend", "core", 29).

    Trailing numeric token is the shard group. Slug values are kept as-is so
    span attributes match workflow artifact names.
    """
    suffix = artifact_dir_name.removeprefix("junit-results-")
    parts = suffix.split("-")
    group = int(parts[-1]) if len(parts) > 1 and parts[-1].isdigit() else None
    name_parts = parts[:-1] if group is not None else parts
    suite, segment = split_artifact_name(name_parts)
    return suite, segment, group


def collect_artifact_infos(artifacts_root: Path) -> list[ArtifactInfo]:
    artifact_dirs = sorted(d for d in artifacts_root.iterdir() if d.is_dir())
    flat = not artifact_dirs
    if flat:
        artifact_dirs = [artifacts_root]
    parsed: list[tuple[Path, str, str, int | None, int]] = []
    for d in artifact_dirs:
        base_name, attempt = split_attempt_suffix(d.name)
        parsed.append((d, *derive_suite_segment_and_group(base_name), attempt))

    groups_by_shard_key: dict[tuple[str, str], set[int]] = {}
    for _, suite, segment, group, _attempt in parsed:
        if group is not None:
            groups_by_shard_key.setdefault((suite, segment), set()).add(group)

    shard_totals = {
        key: max(groups) if min(groups) == 1 and len(groups) == max(groups) else None
        for key, groups in groups_by_shard_key.items()
    }

    return [
        ArtifactInfo(
            path=d,
            suite=suite,
            segment=segment,
            group=group,
            total=shard_totals.get((suite, segment)),
            attempt=attempt,
            flat=flat,
        )
        for d, suite, segment, group, attempt in parsed
    ]


# ---------- junit parsing ----------


def is_retry_attempt(tag: str) -> bool:
    return tag.startswith("rerun") or tag in ("flakyFailure", "flakyError")


def is_quarantined_xfail(skipped: Any) -> bool:
    """A quarantined test that still fails, as opposed to a deliberate expected failure.

    The engineering analytics product reads ``xfailed`` as a quarantined failure. Any other
    xfail stays ``skipped``: it failed as designed, so it is not evidence of a broken test.
    """
    return skipped.get("type") == "pytest.xfail" and skipped.get("message", "").startswith(
        QUARANTINE_XFAIL_REASON_PREFIX
    )


def classify_testcase(testcase: Any) -> tuple[str, int]:
    """Return (outcome, attempts) from a single `<testcase>` element.

    pytest's junitxml records nothing for pytest-rerunfailures attempts (a
    rerun report is neither passed, failed, nor skipped), so the root
    conftest's `posthog-junit-timings` plugin surfaces the retry count as a
    `posthog.reruns` testcase property. `<rerunFailure>`/`<rerunError>`
    children from other junit producers are honored too. Walk children once.
    """
    rerun_count = 0
    final_outcome: str | None = None
    for child in testcase:
        tag = child.tag
        if tag == "properties":
            for prop in child.findall("property"):
                if prop.get("name") == "posthog.reruns":
                    try:
                        rerun_count += max(0, int(prop.get("value", "0")))
                    except ValueError:
                        pass
        elif is_retry_attempt(tag):
            rerun_count += 1
        elif tag in ("failure", "error", "skipped") and final_outcome is None:
            if is_quarantined_xfail(child):
                final_outcome = "xfailed"
            else:
                final_outcome = "failed" if tag == "failure" else tag
    if final_outcome is None:
        final_outcome = "rerun_passed" if rerun_count else "passed"
    return final_outcome, 1 + rerun_count


def to_pytest_nodeid(classname: str, name: str) -> str:
    """`posthog.hogql.test.test_resolver.TestResolver`, `test_x` → `posthog/hogql/test/test_resolver/TestResolver::test_x`.

    JUnit drops the `.py` and the file/class boundary; this is a best-effort
    reconstruction that's stable for grouping in queries.
    """
    return f"{classname.replace('.', '/')}::{name}" if classname else name


def to_pytest_selector(file: str, classname: str, name: str) -> str:
    """Runnable pytest selector 'path/to/test_x.py::TestClass::test_y' from JUnit's `file` + `classname`.

    Unlike `to_nodeid`, JUnit's `file` gives the exact module boundary, so nothing is guessed: the
    class portion is `classname` with the file's module prefix stripped. Returns '' when JUnit omits
    `file` (external shards) or the shape is unexpected — consumers fall back to the nodeid.
    """
    if not file or not name:
        return ""
    module = file[:-3].replace("/", ".") if file.endswith(".py") else ""
    if not classname:
        return f"{file}::{name}"
    if module and classname.startswith(module):
        class_part = classname[len(module) :].lstrip(".")
        return f"{file}::{class_part}::{name}" if class_part else f"{file}::{name}"
    return ""


def normalize_jest_file(file: str, jest_root: str = "frontend") -> str:
    """Normalize Jest's working-directory-relative path into a repo-relative path.

    The jest cwd differs per suite: frontend tests run from ``frontend/`` (their ``file``
    attribute escapes to siblings as ``../products/...``), nodejs tests from ``nodejs/``,
    and replay-shared from ``common/replay-shared/``. Joining onto the wrong root either
    mangles the path or drops the file as un-normalizable, so the root follows the
    artifact's suite.
    """
    return _normalize_repo_file(file, jest_root)


def _normalize_repo_file(file: str, root: str) -> str:
    if not file:
        return ""
    normalized = posixpath.normpath(posixpath.join(root, file.replace("\\", "/")))
    if normalized == ".." or normalized.startswith(("../", "/")):
        return ""
    return normalized


def jest_root_for_suite(suite: str) -> str:
    if suite == "nodejs":
        return "nodejs"
    if suite == "replay-shared":
        return "common/replay-shared"
    return "frontend"


def normalize_pytest_file(file: str) -> str:
    """Keep a pytest JUnit ``file`` attribute only when it stays inside the repo.

    pytest reports the decorator's own source file for tests wrapped in ``mock.patch``,
    ``time_machine``, or ``parameterized``, which arrives as a path into site-packages
    (``../../../opt/.../unittest/mock.py``). Such a path can never resolve an owner, so it is
    discarded here and the caller falls back to inferring the file from the JUnit classname.
    """
    return _normalize_repo_file(file, ".")


def infer_pytest_file(classname: str) -> str:
    """Find a safe pytest file path from a JUnit classname."""
    parts = classname.split(".")
    if not parts or any(not part or "/" in part or "\\" in part for part in parts):
        return ""

    for module_length in range(len(parts), 0, -1):
        candidate = REPO_ROOT.joinpath(*parts[:module_length]).with_suffix(".py")
        if candidate.is_file():
            return candidate.relative_to(REPO_ROOT).as_posix()

    for module_length, part in enumerate(parts, start=1):
        if part.startswith("test_") or part.endswith("_test"):
            return Path(*parts[:module_length]).with_suffix(".py").as_posix()
    return ""


def test_identity(
    runner: Runner, file: str, classname: str, name: str, jest_root: str = "frontend"
) -> tuple[str, str, str, Literal["junit", "inferred", "missing"]]:
    """Return normalized file, stable id, selector, and file source for one runner's JUnit shape."""
    if runner == "jest":
        normalized_file = normalize_jest_file(file, jest_root)
        selector = f"{normalized_file}::{name}" if normalized_file and name else ""
        file_source: Literal["junit", "inferred", "missing"] = "junit" if normalized_file else "missing"
        return normalized_file, selector or name, selector, file_source

    junit_file = normalize_pytest_file(file)
    normalized_file = junit_file or infer_pytest_file(classname)
    file_source = "junit" if junit_file else "inferred" if normalized_file else "missing"
    return (
        normalized_file,
        to_pytest_nodeid(classname, name),
        to_pytest_selector(normalized_file, classname, name),
        file_source,
    )


def product_name(junit_filename: str) -> str:
    """`junit-product-<name>.xml` → `<name>`; '' for any other junit filename."""
    if not junit_filename.startswith("junit-product-") or not junit_filename.endswith(".xml"):
        return ""
    return junit_filename[len("junit-product-") : -len(".xml")]


def product_shard_info(info: ArtifactInfo, junit_filename: str) -> ArtifactInfo:
    """Give each product its own suite/segment so its spans form a distinct, readable trace.

    Product shards arrive in bin-packed `product-junit-results-<job-index>` artifacts, so the
    artifact-derived suite/segment is a meaningless `product-junit-results`; the product name
    lives in the JUnit filename instead. Keep `<job-index>` as the group so a product split across
    buckets stays one trace per bucket rather than colliding with its siblings into a single trace.
    """
    product = product_name(junit_filename)
    if not product:
        return info
    return replace(info, suite="product", segment=product, total=None)


_FLAT_JEST_JUNIT_NAME = re.compile(r"^junit-(?P<segment>.+)-(?P<chunk>\d+)\.xml$")
_FLAT_NODEJS_JUNIT_NAME = re.compile(r"^junit-nodejs-(?P<chunk>\d+)\.xml$")
_FLAT_NODEJS_VARIANT_JUNIT_NAME = re.compile(r"^junit-nodejs-(?P<segment>.+)\.xml$")


def flat_shard_info(info: ArtifactInfo, junit_filename: str, runner: Runner) -> ArtifactInfo:
    """Recover Jest shard identity from the JUnit filename when the download landed flat.

    download-artifact extracts a single matching artifact directly into the download path on any
    workflow attempt, so the artifact name cannot provide its job identity or attempt. The JUnit
    filename supplies the Jest job identity, and the workflow context supplies the attempt. Recover
    both so re-run filtering and recovery joins use the same identity as subdirectory downloads.
    """
    if not info.flat or runner != "jest":
        return info
    match = _FLAT_NODEJS_JUNIT_NAME.match(junit_filename)
    if match is not None:
        return replace(
            info,
            suite="nodejs",
            segment=f"shard-{match.group('chunk')}",
            group=int(match.group("chunk")),
            total=None,
            attempt=current_run_attempt(),
        )
    match = _FLAT_NODEJS_VARIANT_JUNIT_NAME.match(junit_filename)
    if match is not None:
        return replace(
            info,
            suite="nodejs",
            segment=match.group("segment"),
            group=None,
            total=None,
            attempt=current_run_attempt(),
        )
    match = _FLAT_JEST_JUNIT_NAME.match(junit_filename)
    if match is None:
        return info
    return replace(
        info,
        suite="frontend",
        segment=match.group("segment"),
        group=int(match.group("chunk")),
        total=None,
        attempt=current_run_attempt(),
    )


def parse_iso_utc(value: str) -> datetime | None:
    """Parse an ISO 8601 timestamp (pytest emits naive); treat as UTC."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_testsuite_properties(suite_elem: Any) -> dict[str, str]:
    """Extract `<properties><property name=.. value=../></properties>` from `<testsuite>`.

    Pytest writes these via `record_testsuite_property` /
    `xml.add_global_property`. Returns an empty dict when no `<properties>` block
    exists (e.g., external shards without the `posthog-junit-timings` plugin).
    """
    properties_elem = suite_elem.find("properties")
    if properties_elem is None:
        return {}
    result: dict[str, str] = {}
    for prop in properties_elem.findall("property"):
        name = prop.get("name")
        value = prop.get("value")
        if name and value is not None:
            result[name] = value
    return result


def load_jest_quarantine_signals(artifact_path: Path) -> frozenset[str]:
    """Read best-effort tolerated-failure markers emitted by Jest workers in this artifact."""
    test_ids: set[str] = set()
    bytes_read = 0
    for signal_path in sorted(artifact_path.glob(JEST_QUARANTINE_SIGNAL_GLOB)):
        try:
            bytes_read += signal_path.stat().st_size
            if bytes_read > MAX_QUARANTINE_SIGNAL_BYTES:
                logger.warning("ignored oversized Jest quarantine signals in %s", artifact_path)
                return frozenset(test_ids)
            with signal_path.open() as signals:
                for line in signals:
                    try:
                        signal = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    test_id = signal.get("test_id") if isinstance(signal, dict) else None
                    if isinstance(test_id, str) and 0 < len(test_id) <= 16_384:
                        test_ids.add(test_id)
        except OSError as exc:
            logger.warning("failed to read %s: %s", signal_path, exc)
    return frozenset(test_ids)


def parse_shard(
    xml_path: Path,
    info: ArtifactInfo,
    runner: Runner = DEFAULT_RUNNER,
    quarantined_test_ids: frozenset[str] = frozenset(),
) -> Shard | None:
    """One Shard per junit XML file. Tolerant of malformed input."""
    try:
        root = ET.parse(xml_path).getroot()
    except ET.ParseError as exc:
        logger.warning("failed to parse %s: %s", xml_path, exc)
        return None

    suite_elements = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suite_elements:
        return None

    info = flat_shard_info(product_shard_info(info, xml_path.name), xml_path.name, runner)
    jest_root = jest_root_for_suite(info.suite)

    # jest-junit writes one <testsuite> per test file, each with a real start timestamp
    # and its own `perfStats.runtime` as `time`, in both serial and parallel layouts — so
    # the same parsing path serves both and no serial-specific reconstruction is needed.
    tests: list[TestCase] = []
    file_durations: list[float] = []
    file_launch_seconds: list[float] = []
    setup_seconds = 0.0
    # Per-suite timestamps for wall bounds. jest-junit gives each testsuite (= test file)
    # its own start timestamp + per-file `time` (= perfStats.runtime), so the union of
    # per-suite spans is the shard's wall in both serial and parallel layouts. Per-file
    # launch+teardown is suite_time - sum(test durations): module load, setupFilesAfterEnv,
    # worker boot, per-file teardown. That's the "time wasted in setup" signal.
    per_suite_anchor: list[tuple[datetime | None, float, float]] = []
    suite_spans: list[tuple[datetime, datetime]] = []
    for suite_elem in suite_elements:
        suite_start = parse_iso_utc(suite_elem.get("timestamp", ""))
        try:
            suite_wall = max(0.0, float(suite_elem.get("time", "0")))
        except ValueError:
            suite_wall = 0.0
        if suite_start is not None:
            suite_spans.append((suite_start, suite_start + timedelta(seconds=suite_wall)))
        properties = parse_testsuite_properties(suite_elem)
        try:
            suite_setup_seconds = max(0.0, float(properties.get("posthog.setup_seconds", "0")))
        except ValueError:
            suite_setup_seconds = 0.0
        suite_setup_seconds = min(suite_setup_seconds, suite_wall)
        setup_seconds += suite_setup_seconds
        per_suite_anchor.append((suite_start, suite_setup_seconds, suite_wall))
        file_testcase_seconds = 0.0
        for tc in suite_elem.iter("testcase"):
            classname = tc.get("classname", "")
            name = tc.get("name", "")
            file, nodeid, selector, file_source = test_identity(runner, tc.get("file", ""), classname, name, jest_root)
            outcome, attempts = classify_testcase(tc)
            if outcome == "passed" and nodeid in quarantined_test_ids:
                outcome = "xfailed"
            try:
                duration = max(0.0, float(tc.get("time", "0")))
            except ValueError:
                duration = 0.0
            for child in tc:
                if is_retry_attempt(child.tag):
                    try:
                        duration += max(0.0, float(child.get("time", "0")))
                    except ValueError:
                        pass
            file_testcase_seconds += duration
            tests.append(
                TestCase(
                    nodeid=nodeid,
                    classname=classname,
                    name=name,
                    file=file,
                    file_source=file_source,
                    selector=selector,
                    duration_seconds=duration,
                    start=datetime.min,
                    end=datetime.min,
                    outcome=outcome,
                    attempts=attempts,
                    runner_name=parse_testsuite_properties(tc).get("posthog.runner_name", ""),
                )
            )
        file_durations.append(file_testcase_seconds)
        file_launch_seconds.append(max(0.0, suite_wall - file_testcase_seconds))

    if not file_durations:
        return None

    # Wall bounds from the union of per-suite spans (works for both serial and parallel
    # layouts: serial suites tile, parallel suites overlap — either way the span extrema
    # bound the run).
    if not suite_spans:
        return None
    start = min(span[0] for span in suite_spans)
    end = max(span[1] for span in suite_spans)
    wall_seconds = (end - start).total_seconds()
    testcase_seconds = sum(file_durations)

    # Per-test windows: each suite's tests run contiguously from that suite's own
    # (timestamp + setup gap) anchor — the historical behavior for both runners.
    tests_with_windows: list[TestCase] = []
    cursor_index = 0
    for suite_index, suite_elem in enumerate(suite_elements):
        case_count = sum(1 for _ in suite_elem.iter("testcase"))
        suite_test_start, suite_setup, _ = per_suite_anchor[suite_index]
        anchor = suite_test_start + timedelta(seconds=suite_setup) if suite_test_start is not None else None
        for _ in range(case_count):
            test = tests[cursor_index]
            base = anchor if anchor is not None else start
            repl = replace(test, start=base, end=base + timedelta(seconds=test.duration_seconds))
            anchor = repl.end
            tests_with_windows.append(repl)
            cursor_index += 1

    return Shard(
        info=info,
        junit_filename=xml_path.name,
        start=start,
        end=end,
        testcase_seconds=testcase_seconds,
        overhead_seconds=max(0.0, wall_seconds - testcase_seconds),
        tests=tests_with_windows,
        setup_seconds=setup_seconds,
        file_launch_seconds=file_launch_seconds,
    )


def collect_shards(artifacts_root: Path, runner: Runner = DEFAULT_RUNNER) -> list[Shard]:
    shards: list[Shard] = []
    for artifact in collect_artifact_infos(artifacts_root):
        quarantined_test_ids = load_jest_quarantine_signals(artifact.path) if runner == "jest" else frozenset()
        for xml_path in sorted(artifact.path.rglob("junit*.xml")):
            shard = parse_shard(xml_path, artifact, runner, quarantined_test_ids)
            if shard is not None:
                shards.append(shard)
    return shards


# ---------- threshold filter ----------


def should_emit(test: TestCase, min_duration_seconds: float, prior_failed: frozenset[str] = frozenset()) -> bool:
    """Emit signal-bearing testcases: failures, errors, xfails, reruns, or above the duration threshold.

    ``prior_failed`` (re-run attempts only) holds the nodeids that failed in an earlier attempt of
    the same job: their passes are the same-commit recovery proof and are kept however fast.
    """
    if test.outcome in ("failed", "error", "xfailed"):
        return True
    if test.attempts > 1:
        return True
    if test.outcome == "passed" and test.nodeid in prior_failed:
        return True
    return test.duration_seconds >= min_duration_seconds


def filter_shards(
    shards: list[Shard],
    min_duration_seconds: float,
    prior_failed_by_job: dict[str, frozenset[str]] | None = None,
) -> list[Shard]:
    """Prune sub-threshold passing tests; preserve shard wall-time bounds and order."""
    prior_failed_by_job = prior_failed_by_job or {}

    def kept_tests(shard: Shard) -> list[TestCase]:
        prior_failed = prior_failed_by_job.get(job_trace_key(shard.info), frozenset())
        return [t for t in shard.tests if should_emit(t, min_duration_seconds, prior_failed)]

    return [
        Shard(
            info=s.info,
            junit_filename=s.junit_filename,
            start=s.start,
            end=s.end,
            testcase_seconds=s.testcase_seconds,
            overhead_seconds=s.overhead_seconds,
            tests=kept_tests(s),
            setup_seconds=s.setup_seconds,
            file_launch_seconds=s.file_launch_seconds,
        )
        for s in shards
    ]


# ---------- re-run attempts ----------


def current_run_attempt() -> int:
    """The workflow run attempt this emit runs under; 1 outside CI or on malformed input."""
    try:
        return max(1, int(os.environ.get("GITHUB_RUN_ATTEMPT", "1") or "1"))
    except ValueError:
        return 1


# ci-backend.yml greps for this function name to decide whether the checked-out script may emit
# on a re-run attempt; keep the name in sync with that probe if it ever changes.
def partition_run_attempt(shards: list[Shard], run_attempt: int) -> tuple[list[Shard], dict[str, frozenset[str]]]:
    """Split parsed shards for a re-run attempt: the shards this attempt executed, plus the
    nodeids that failed in earlier attempts keyed by job.

    Emitting only the current attempt's shards keeps an attempt from re-reporting shards it
    never ran (each run attempt's resource attributes stamp every span it emits). The per-job
    keying scopes recovery proof to the same matrix leg: a pass in a different leg runs a
    different config and proves nothing about the failure.
    """
    current = [s for s in shards if s.info.attempt == run_attempt]
    prior_failed: dict[str, set[str]] = {}
    for shard in shards:
        if shard.info.attempt >= run_attempt:
            continue
        for test in shard.tests:
            if test.outcome in ("failed", "error"):
                prior_failed.setdefault(job_trace_key(shard.info), set()).add(test.nodeid)
    return current, {key: frozenset(nodeids) for key, nodeids in prior_failed.items()}


# ---------- workflow context ----------


def get_pull_request_number() -> int | None:
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path:
        try:
            payload = json.loads(Path(event_path).read_text())
        except (OSError, json.JSONDecodeError):
            payload = {}
        number = payload.get("number")
        if isinstance(number, int):
            return number
    ref_parts = os.environ.get("GITHUB_REF", "").split("/")
    if len(ref_parts) >= 3 and ref_parts[0] == "refs" and ref_parts[1] == "pull" and ref_parts[2].isdigit():
        return int(ref_parts[2])
    return None


def get_run_url() -> str:
    if depot_url := os.environ.get("DEPOT_JOB_URL"):
        match = re.match(r"^(https://depot\.dev/orgs/[^/?]+/workflows/[a-z0-9]+)(?=/|[?#]|$)", depot_url)
        return match[1] if match else ""
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not repo or not run_id:
        return ""
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    return f"{server}/{repo}/actions/runs/{run_id}"


def workflow_resource_attributes() -> dict[str, str | int]:
    """Resource attributes attached to every span — pre-aggregation context for the run."""
    keys = ("WORKFLOW", "RUN_ID", "RUN_NUMBER", "RUN_ATTEMPT", "REF", "SHA", "ACTOR", "REPOSITORY")
    attrs: dict[str, str | int] = {f"ci.{k.lower()}": os.environ.get(f"GITHUB_{k}", "") for k in keys}
    run_url = get_run_url()
    attrs["ci.engine"] = "depot_ci" if os.environ.get("DEPOT_JOB_URL") else "github_actions"
    if attrs["ci.engine"] == "depot_ci":
        if run_url:
            attrs["ci.native_workflow_run_id"] = run_url.rsplit("/", 1)[1]
    else:
        attrs["ci.native_workflow_run_id"] = os.environ.get("GITHUB_RUN_ID", "")
    attrs["ci.event_name"] = os.environ.get("GITHUB_EVENT_NAME", "")
    attrs["ci.head_ref"] = os.environ.get("GITHUB_HEAD_REF", "")
    attrs["ci.base_ref"] = os.environ.get("GITHUB_BASE_REF", "")
    attrs["ci.ref_name"] = os.environ.get("GITHUB_REF_NAME", "")
    # Branch name regardless of event: PR source branch, else the pushed branch.
    attrs["ci.branch"] = os.environ.get("GITHUB_HEAD_REF") or os.environ.get("GITHUB_REF_NAME", "")
    pr_number = get_pull_request_number()
    if pr_number is not None:
        attrs["ci.pr_number"] = pr_number
    attrs["ci.run_url"] = run_url
    return {k: v for k, v in attrs.items() if v != ""}


# ---------- OTLP export ----------


def deterministic_trace_id(run_id: str, run_attempt: str, job_key: str, *, ci_engine: str = "github_actions") -> int:
    """One trace ID per (engine, run_id, run_attempt, job). Reruns of the same attempt collide intentionally."""
    namespace = "" if ci_engine == "github_actions" else f"{ci_engine}:"
    digest = hashlib.sha256(f"{namespace}{run_id}:{run_attempt}:{job_key}".encode()).digest()
    return int.from_bytes(digest[:16], "big")  # OTLP trace IDs are 128-bit (16 bytes).


class _FixedTraceIdGenerator(IdGenerator):
    """Force every span to share whatever trace ID is currently set.

    `trace_id` is mutated between jobs so each job's root span (and its inherited
    test children) lands in its own trace while sharing one provider/exporter.
    """

    def __init__(self, trace_id: int = 0) -> None:
        self.trace_id = trace_id

    def generate_trace_id(self) -> int:
        return self.trace_id

    def generate_span_id(self) -> int:
        span_id = secrets.randbits(64)
        while span_id == 0:
            span_id = secrets.randbits(64)
        return span_id


def _to_ns(dt: datetime) -> int:
    return int(dt.timestamp() * 1_000_000_000)


def job_trace_key(info: ArtifactInfo) -> str:
    """Stable per-job identity; folds into the trace ID so each job is its own trace."""
    return f"{info.suite}:{info.segment}:{info.group}"


def job_trace_name(workflow: str, info: ArtifactInfo) -> str:
    """Human trace name `<workflow> / <job>` derived from the artifact, e.g. `Backend CI / core (29)`."""
    job = f"{info.segment} ({info.group})" if info.group is not None else info.segment
    return f"{workflow} / {job}"


def owner_team_lookup() -> Callable[[str], str]:
    """Repo-relative test file -> primary owning team slug, '' when unowned.

    Resolution is capture-time on purpose: a test is attributed to whoever owned it when it
    ran. Ownership is best-effort next to the timings themselves, so every failure — a resolver
    that can't load (a base checkout predating `packages/owners-yaml`) or one file that won't resolve —
    degrades to no stamp, leaving those spans in the reader's `unowned` bucket rather than
    losing the emit.
    """
    try:
        # The explicit root skips the resolver's own `git rev-parse`, whose failure would
        # silently unown every span in the run.
        resolver = OwnersResolver(REPO_ROOT)
    except Exception:
        logger.exception("owners resolver unavailable; emitting spans without team attribution")
        return lambda _file: ""

    @cache
    def lookup(file: str) -> str:
        if not file:
            return ""
        try:
            owners = resolver.resolve(file).owners
        except Exception:
            logger.exception("owners resolution failed for %s; emitting span without team attribution", file)
            return ""
        return first_team_owner(owners)

    return lookup


def emit_traces(shards: list[Shard], endpoint: str, token: str, runner: Runner = DEFAULT_RUNNER) -> None:
    """Emit one trace per job: a `<workflow> / <job>` root span with test children, shipped via OTLP HTTP."""
    run_id = os.environ.get("GITHUB_RUN_ID", "0")
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    service_name = SERVICE_NAMES[runner]
    suites = {shard.info.suite for shard in shards}
    if runner == "jest" and suites:
        # Prefer a jest sub-suite label (ci-nodejs, ci-frontend) when the artifact run is
        # homogeneous; GITHUB_WORKFLOW's real value still rides on ci.workflow either way.
        if len(suites) == 1:
            service_name = SUITE_SERVICE_NAMES.get(next(iter(suites)), service_name)
    workflow = os.environ.get("GITHUB_WORKFLOW", "") or service_name

    id_generator = _FixedTraceIdGenerator()
    resource = Resource.create({"service.name": service_name, **workflow_resource_attributes()})
    provider = TracerProvider(resource=resource, id_generator=id_generator)
    exporter = OTLPSpanExporter(endpoint=endpoint, headers={"Authorization": f"Bearer {token}"})
    provider.add_span_processor(BatchSpanProcessor(exporter, max_export_batch_size=SPAN_BATCH_SIZE))
    tracer = provider.get_tracer(INSTRUMENTATION_NAME, INSTRUMENTATION_VERSION)

    if not shards:
        provider.shutdown()
        return

    owner_of = owner_team_lookup()
    for shard in shards:
        # Mutate the shared generator before each job so its root span (and the test
        # children that inherit the active parent's trace ID) form a distinct trace.
        id_generator.trace_id = deterministic_trace_id(
            str(resource.attributes.get("ci.native_workflow_run_id") or run_id),
            run_attempt,
            job_trace_key(shard.info),
            ci_engine=str(resource.attributes["ci.engine"]),
        )
        _emit_shard_span(tracer, shard, job_trace_name(workflow, shard.info), owner_of, runner)

    provider.shutdown()


def _emit_shard_span(
    tracer: trace.Tracer,
    shard: Shard,
    root_name: str,
    owner_of: Callable[[str], str],
    runner: Runner = DEFAULT_RUNNER,
) -> bool:
    """Emit the job's root span and its test children. Returns True iff any child has Error."""
    info = shard.info
    shard_span = tracer.start_span(root_name, start_time=_to_ns(shard.start))
    shard_span.set_attribute("shard.suite", info.suite)
    shard_span.set_attribute("shard.segment", info.segment)
    if info.group is not None:
        shard_span.set_attribute("shard.group", info.group)
    if info.total is not None:
        shard_span.set_attribute("shard.total", info.total)
    shard_span.set_attribute("shard.junit_filename", shard.junit_filename)
    shard_span.set_attribute("shard.testcase_seconds", shard.testcase_seconds)
    shard_span.set_attribute("shard.overhead_seconds", shard.overhead_seconds)
    shard_span.set_attribute("shard.setup_seconds", shard.setup_seconds)

    has_error = False
    with trace.use_span(shard_span, end_on_exit=False):
        # Surface the pre-first-test gap (imports, collection, session/package fixtures)
        # as its own span — without it, the cursor-based reconstruction would visually
        # collapse this overhead into the first test's window.
        if shard.setup_seconds > 0:
            setup_span = tracer.start_span("setup", start_time=_to_ns(shard.start))
            setup_span.set_attribute("shard.setup_seconds", shard.setup_seconds)
            setup_span.end(end_time=_to_ns(shard.start + timedelta(seconds=shard.setup_seconds)))

        # Pytest runs serially within a shard (no `-n` flag — confirmed in pytest.ini),
        # so parse-time cumulative durations give non-overlapping per-test windows
        # that stay stable even after threshold filtering.
        for test in shard.tests:
            test_span = tracer.start_span(test.nodeid, start_time=_to_ns(test.start))
            test_span.set_attribute("test.runner", runner)
            test_span.set_attribute("test.job_key", job_trace_key(info))
            test_span.set_attribute("test.outcome", test.outcome)
            test_span.set_attribute("test.attempts", test.attempts)
            if test.runner_name:
                test_span.set_attribute("test.runner_name", test.runner_name)
            test_span.set_attribute("test.classname", test.classname)
            test_span.set_attribute("test.name", test.name)
            if test.file:
                test_span.set_attribute("test.file", test.file)
            test_span.set_attribute("test.file_source", test.file_source)
            if test.selector:
                test_span.set_attribute("test.selector", test.selector)
            owner_team = owner_of(test.file)
            if owner_team:
                test_span.set_attribute("test.owner_team", owner_team)
            if test.outcome in ("failed", "error"):
                test_span.set_status(Status(StatusCode.ERROR))
                has_error = True
            test_span.end(end_time=_to_ns(test.end))

    if has_error:
        shard_span.set_status(Status(StatusCode.ERROR))
    shard_span.end(end_time=_to_ns(shard.end))
    return has_error


# ---------- timings JSON ----------

TIMINGS_SCHEMA_VERSION = 1


def _percentile(sorted_values: list[float], fraction: float) -> float:
    """Nearest-rank percentile; the values come in pre-sorted."""
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, math.ceil(fraction * len(sorted_values)) - 1))
    return sorted_values[index]


def shard_metrics(shard: Shard) -> dict[str, Any]:
    """Per-job (one JUnit XML) timings payload consumed by bin/report-jest-timings."""
    info = shard.info
    wall_seconds = (shard.end - shard.start).total_seconds()

    # Per-file launch+teardown, aligned to the distinct-file order the suites emit.
    # filter_shards drops tests but keeps file_launch_seconds aligned by construction
    # only when the kept tests preserve every file's first appearance, so rebuild the
    # expensive split from the full shard whenever it's still consistent, and degrade
    # to shard-level totals otherwise.
    launch_overhead: dict[str, float] = {}
    if shard.file_launch_seconds:
        files = list(dict.fromkeys(t.file for t in shard.tests))
        if len(files) == len(shard.file_launch_seconds):
            launch_overhead = {file: max(0.0, v) for file, v in zip(files, shard.file_launch_seconds)}
    launch_seconds = sum(launch_overhead.values()) if launch_overhead else sum(shard.file_launch_seconds or [])

    durations = sorted(t.duration_seconds for t in shard.tests)
    slowest = sorted(shard.tests, key=lambda t: t.duration_seconds, reverse=True)
    result: dict[str, Any] = {
        "suite": info.suite,
        "segment": info.segment,
        "group": info.group,
        "total": info.total,
        "junit_filename": shard.junit_filename,
        "test_count": len(shard.tests),
        "file_count": len(launch_overhead) if launch_overhead else len(dict.fromkeys(t.file for t in shard.tests)),
        "wall_seconds": round(wall_seconds, 3),
        "testcase_seconds": round(shard.testcase_seconds, 3),
        "overhead_seconds": round(shard.overhead_seconds, 3),
        "launch_seconds": round(launch_seconds, 3),
        "median_test_seconds": round(_percentile(durations, 0.5), 3),
        "p90_test_seconds": round(_percentile(durations, 0.9), 3),
        "max_test_seconds": round(durations[-1] if durations else 0.0, 3),
        "slowest_tests": [
            {
                "name": t.name,
                "file": t.file,
                "duration_seconds": round(t.duration_seconds, 3),
                "start_offset_seconds": round((t.start - shard.start).total_seconds(), 3)
                if t.start != datetime.min
                else None,
                "outcome": t.outcome,
            }
            for t in slowest
        ],
    }
    if launch_overhead:
        result["per_file_launch_overhead_seconds"] = {k: round(v, 3) for k, v in sorted(launch_overhead.items())}
    return result


def build_timings_report(shards: list[Shard], artifacts_root: Path, runner: Runner) -> dict[str, Any]:
    """Assemble the machine-readable payload, ordered dt-start for downstream diffing."""
    suites = sorted({shard.info.suite for shard in shards})
    return {
        "schema_version": TIMINGS_SCHEMA_VERSION,
        "runner": runner,
        "captured_at": datetime.now(tz=UTC).isoformat(),
        "artifacts_root": str(artifacts_root),
        "suites": suites,
        "shards": [
            shard_metrics(shard)
            for shard in sorted(shards, key=lambda s: (s.info.suite, s.info.segment or "", s.info.group or 0))
        ],
    }


# ---------- CLI ----------

# Each token receives an identical copy of the spans (trace IDs are deterministic) —
# transitional dual emission while CI telemetry moves projects.
TOKEN_ENV_VARS = ("POSTHOG_DEVEX_PROJECT_API_TOKEN", "POSTHOG_CI_TRACES_EXTRA_TOKEN")


def emission_tokens(env: Mapping[str, str]) -> list[str]:
    """Distinct project API tokens to emit to, in ``TOKEN_ENV_VARS`` order."""
    tokens = (env.get(var, "") for var in TOKEN_ENV_VARS)
    return list(dict.fromkeys(token for token in tokens if token))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument(
        "artifacts_root",
        type=Path,
        help="directory of downloaded JUnit artifacts (junit-results-backend-*, junit-results-frontend-*, "
        "and product-junit-results-*)",
    )
    parser.add_argument("--runner", choices=tuple(SERVICE_NAMES), default=DEFAULT_RUNNER, help="JUnit producer")
    parser.add_argument(
        "--min-duration-seconds",
        type=float,
        default=0.5,
        help="drop sub-threshold passing testcases (failures/reruns kept regardless)",
    )
    parser.add_argument(
        "--otlp-endpoint",
        default=os.environ.get("POSTHOG_OTLP_TRACES_ENDPOINT", DEFAULT_OTLP_ENDPOINT),
        help=f"OTLP /v1/traces endpoint (default: $POSTHOG_OTLP_TRACES_ENDPOINT or {DEFAULT_OTLP_ENDPOINT})",
    )
    parser.add_argument("--dry-run", action="store_true", help="parse and summarize, do not emit")
    parser.add_argument(
        "--signals-only",
        action="store_true",
        help="emit failures and recovery evidence, but omit ordinary passing tests",
    )
    parser.add_argument(
        "--timings",
        type=Path,
        default=None,
        metavar="PATH",
        help="write per-shard timings JSON to PATH, then exit (no OTLP emission). Pass '-'"
        " to print to stdout. Used by the test-speed report jobs and bin/report-jest-timings.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    args = parse_args(argv if argv is not None else sys.argv[1:])

    if not args.artifacts_root.exists():
        logger.error("artifacts_root does not exist: %s", args.artifacts_root)
        return 0

    try:
        shards = collect_shards(args.artifacts_root, args.runner)
    except Exception:
        logger.exception("failed to collect shards")
        return 0

    run_attempt = current_run_attempt()
    prior_failed_by_job: dict[str, frozenset[str]] = {}
    if run_attempt > 1:
        shards, prior_failed_by_job = partition_run_attempt(shards, run_attempt)
        logger.info(
            "re-run attempt %d: emitting %d re-executed shards (%d jobs carry earlier-attempt failures)",
            run_attempt,
            len(shards),
            len(prior_failed_by_job),
        )

    # Metrics need the full unfiltered run, not the signal-trimmed emission set.
    full_shards = shards
    pre_filter = sum(len(s.tests) for s in shards)
    min_duration_seconds = math.inf if args.signals_only else args.min_duration_seconds
    shards = filter_shards(shards, min_duration_seconds, prior_failed_by_job)
    if args.signals_only:
        shards = [shard for shard in shards if shard.tests]
    post_filter = sum(len(s.tests) for s in shards)
    logger.info(
        "collected %d shards, %d testcases (%d after %.2fs threshold filter)",
        len(shards),
        pre_filter,
        post_filter,
        min_duration_seconds,
    )

    if not shards:
        return 0

    if args.timings is not None:
        payload = json.dumps(build_timings_report(full_shards, args.artifacts_root, args.runner), indent=2)
        if str(args.timings) == "-":
            sys.stdout.write(payload + "\n")
        else:
            args.timings.write_text(payload + "\n")
            logger.info("wrote timings for %d shards to %s", len(full_shards), args.timings)
        return 0

    if args.dry_run or os.environ.get("DRY_RUN") == "1":
        for shard in shards[:3]:
            logger.info(
                "  %s/%s shard %s: %d tests, %.1fs wall",
                shard.info.suite,
                shard.info.segment,
                shard.info.group,
                len(shard.tests),
                (shard.end - shard.start).total_seconds(),
            )
        return 0

    tokens = emission_tokens(os.environ)
    if not tokens:
        logger.warning("none of %s set; skipping emit", ", ".join(TOKEN_ENV_VARS))
        return 0

    for token in tokens:
        # Per-token isolation: one project's ingest failing must not block the other's.
        try:
            emit_traces(shards, args.otlp_endpoint, token, args.runner)
            logger.info("emitted %d testcase spans to %s", post_filter, args.otlp_endpoint)
        except Exception:
            logger.exception("failed to emit traces")

    return 0


if __name__ == "__main__":
    sys.exit(main())
