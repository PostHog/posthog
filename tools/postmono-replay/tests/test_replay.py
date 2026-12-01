import sys
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from replay import DEFAULT_CANDIDATE, Candidate, Case, Replay

HERE = Path(__file__).parent
CASES = HERE.parent / "cases"
CONFIG = HERE.parents[2] / "postmono.toml"
STUB = """
import json, sys
plan = json.loads(open(sys.argv[1]).read())
out = sys.argv[sys.argv.index("--out") + 1]
open(out, "w").write(json.dumps(plan))
"""


def stub_candidate(tmp_path: Path, targets: dict[str, Any]) -> Candidate:
    (tmp_path / "stub.py").write_text(STUB)
    (tmp_path / "plan.json").write_text(json.dumps({"targets": targets}))
    return Candidate([sys.executable, str(tmp_path / "stub.py"), str(tmp_path / "plan.json")])


def one_case(tmp_path: Path, name: str) -> list[Case]:
    cases = tmp_path / "cases"
    cases.mkdir()
    shutil.copy(CASES / f"{name}.json", cases)
    return [Case(path) for path in sorted(cases.glob("*.json"))]


@pytest.mark.parametrize(
    "targets,dropped,kept",
    [
        ({}, ["django:core:*", "llm_analytics:*"], []),
        (
            {
                "django": {
                    "verdict": "run",
                    "variants": {"core": {"run": "subset", "files": ["posthog/api/test/test_a.py"]}},
                },
                "llm_analytics": {"verdict": "run"},
            },
            ["django:core:*", "django:temporal:*"],
            ["llm_analytics:*"],
        ),
    ],
    ids=["runs-nothing", "runs-a-subset-of-a-full-variant"],
)
def test_replay_reports_old_items_the_candidate_drops(
    tmp_path: Path, targets: dict[str, Any], dropped: list[str], kept: list[str]
) -> None:
    report = Replay(CONFIG, stub_candidate(tmp_path, targets)).run(one_case(tmp_path, "model_file"))
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is False
    assert set(dropped) <= set(run["missing"])
    assert not set(kept) & set(run["missing"])


def test_replay_passes_a_superset_and_lists_its_extras(tmp_path: Path) -> None:
    everything = {
        "verdict": "run",
        "variants": {variant: {"run": "full"} for variant in ("core", "temporal", "poe", "compat")},
    }
    targets = {unit: {"verdict": "run"} for unit in json.loads((CASES / "llms_txt.json").read_text())["units"]}
    report = Replay(CONFIG, stub_candidate(tmp_path, {**targets, "django": everything})).run(
        one_case(tmp_path, "llms_txt")
    )
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is True
    assert run["missing"] == []
    assert "surveys:*" in run["extras"]


def test_fixture_cases_never_run_less_than_the_old_planner() -> None:
    cases = [Case(path) for path in sorted(CASES.rglob("*.json"))]
    report = Replay(CONFIG, Candidate(DEFAULT_CANDIDATE)).run(cases)
    problems = [
        (case["id"], run["stage"], run["full_pass"], run.get("error") or run.get("missing"))
        for case in report["cases"]
        for run in case["runs"]
        if not run["clean"]
    ]
    assert problems == []


@pytest.mark.parametrize(
    "accepted,clean",
    [(["llm_analytics:*"], False), (["llm_analytics:*", "django:core:*", "django:temporal:*"], True)],
    ids=["other-missing-items-still-fail", "every-missing-item-accepted"],
)
def test_replay_accepts_only_the_missing_items_a_case_lists(tmp_path: Path, accepted: list[str], clean: bool) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    case["old"]["ready"] = {"units": ["llm_analytics"], "suites": {"django": {"core": "full", "temporal": "full"}}}
    case["accepted_missing"] = {"ready": dict.fromkeys(accepted, "a deliberate change")}
    cases = tmp_path / "cases"
    cases.mkdir()
    (cases / "model_file.json").write_text(json.dumps(case))
    report = Replay(CONFIG, stub_candidate(tmp_path, {})).run([Case(cases / "model_file.json")])
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is clean
    assert set(run["accepted"]) == set(accepted)
    assert not set(run["missing"]) & set(accepted)
