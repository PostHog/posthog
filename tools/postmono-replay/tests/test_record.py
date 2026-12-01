import json
from pathlib import Path
from typing import Any

import pytest

from record import ChangesLog, Checkout, DepotRun, DiscoverLog, EvidenceBuilder, Job, OldSide, RunFacts

CORE = "Django tests – Core (persons-on-events on, events schema legacy), Py 3.14.7, image (1/9)"
POE = "Django tests – Core (persons-on-events off, events schema legacy), Py 3.14.7, image (1/7)"
TEMPORAL = "Django tests – Temporal (persons-on-events off, events schema legacy), Py 3.14.7, image (1/3)"
COMPAT = "Django tests – Core compat (persons-on-events off, events schema legacy), Py 3.14.7, image (1/1)"
JSON_TARGETS = "Django tests – Core json-targets (persons-on-events on, events schema json), Py 3.14.7, image (1/1)"
MATRIX = [
    {"group": "a", "legs": [{"filters": "--filter=@posthog/products-feature-flags --filter=@posthog/products-demo"}]}
]


def depot_run(jobs: list[tuple[str, str, str]]) -> DepotRun:
    return DepotRun(
        "run", "2026-12-01T12:00:00Z", [Job(key, f"ci-backend.yml:{key}", name, status) for key, name, status in jobs]
    )


@pytest.mark.parametrize(
    "jobs,selection,expected",
    [
        (
            [("turbo-tests:matrix-0", "Product tests", "skipped"), ("django:matrix-00", CORE, "finished")],
            {"mode": "selected", "core_files": "posthog/test/test_a.py posthog/test/test_b.py"},
            {"units": [], "suites": {"django": {"core": ["posthog/test/test_a.py", "posthog/test/test_b.py"]}}},
        ),
        (
            [
                ("turbo-tests:matrix-0", "Product tests", "finished"),
                ("django:matrix-00", CORE, "finished"),
                ("django:matrix-01", POE, "finished"),
                ("django:matrix-02", TEMPORAL, "failed"),
                ("django:matrix-03", COMPAT, "finished"),
                ("django:matrix-04", JSON_TARGETS, "finished"),
            ],
            {"mode": "full"},
            {
                "units": ["demo", "feature_flags"],
                "suites": {"django": {"core": "full", "poe": "full", "temporal": "full", "compat": "full"}},
            },
        ),
        (
            [("turbo-tests:matrix-0", "Product tests", "finished"), ("django:matrix-00", CORE, "skipped")],
            {"mode": "skip"},
            {"units": ["demo", "feature_flags"]},
        ),
    ],
    ids=["draft-runs-no-product-jobs", "full-run-maps-every-variant", "skipped-django-job-runs-nothing"],
)
def test_old_side_is_what_the_run_started(
    jobs: list[tuple[str, str, str]], selection: dict[str, Any], expected: dict[str, Any]
) -> None:
    result = {"matrix": MATRIX, "selection": selection}
    package_dirs = {"feature-flags": "feature_flags", "demo": "demo"}
    assert OldSide(depot_run(jobs), result, package_dirs).as_case() == expected


@pytest.mark.parametrize(
    "selection,changed,expected",
    [
        (
            {"durations": {"total_seconds": 10}, "snob": {"status": "ok"}, "combined": {"segments": {"core": []}}},
            ["products/demo/backend/prompts/a.md"],
            {"status": "not_run", "sees_cascades": None},
        ),
        (
            {"durations": {"total_seconds": 0}, "snob": {"status": "ok"}, "combined": {"segments": {"core": ["t.py"]}}},
            ["posthog/a.py"],
            {"status": "failed", "sees_cascades": None},
        ),
        (
            {
                "durations": {"total_seconds": 10},
                "snob": {"status": "error"},
                "combined": {"segments": {"core": ["t.py"]}},
            },
            ["posthog/a.py"],
            {"status": "ok", "sees_cascades": False},
        ),
    ],
    ids=["no-python-file-is-not-run", "missing-durations-is-failed", "failed-snob-is-blind-to-cascades"],
)
def test_selector_artifact_never_reads_as_more_trusted_than_turbo_discover_treats_it(
    selection: dict[str, Any], changed: list[str], expected: dict[str, Any], tmp_path: Path
) -> None:
    evidence = EvidenceBuilder(Checkout(tmp_path), {}).selector(selection, changed)
    assert evidence is not None
    assert {"status": evidence["status"], "sees_cascades": evidence.get("sees_cascades")} == expected


@pytest.mark.parametrize(
    "telemetry,labels,stage",
    [
        ({"event_type": "pull_request", "pr_draft": True, "merge_queue": True}, [], "queue"),
        ({"event_type": "pull_request", "pr_draft": True, "skip_reason": "disabled"}, [], "draft"),
        ({"event_type": "pull_request", "pr_draft": False, "skip_reason": "disabled"}, [], "unnarrowed"),
        ({"event_type": "pull_request", "pr_draft": True}, ["run-ci-backend"], "forced"),
        ({"event_type": "pull_request", "rearmed_by_queue_kick": True}, [], "recovery"),
        ({"event_type": "schedule"}, [], "master"),
    ],
    ids=["queue-heads-open-as-drafts", "draft-ranks-above-kill-switch", "kill-switch", "label", "rearmed", "cron"],
)
def test_stage_follows_the_recorded_run(telemetry: dict[str, Any], labels: list[str], stage: str) -> None:
    result = {"telemetry": {"sha": "abc", **telemetry}, "matrix": [], "selection": {}}
    discover = DiscoverLog(f"noise\nResult: {json.dumps(result)}\n")
    changes = ChangesLog("Filter legacy = true\nFilter schema = false\n")
    assert RunFacts(depot_run([]), discover, changes, labels).stage() == stage
