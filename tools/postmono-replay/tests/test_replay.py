import sys
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import replay
from floor import SafetyFloor
from replay import DEFAULT_CANDIDATE, Candidate, Case, Replay

HERE = Path(__file__).parent
CASES = HERE.parent / "cases"
STUB = """
import json, sys
plan = json.loads(open(sys.argv[1]).read())
out = sys.argv[sys.argv.index("--out") + 1]
open(out, "w").write(json.dumps(plan))
"""
TRACEBACK_EXIT_2 = """
import sys, traceback
try:
    raise KeyError("stage")
except KeyError:
    traceback.print_exc()
    sys.exit(2)
"""


def stub_candidate(tmp_path: Path, targets: dict[str, Any]) -> Candidate:
    (tmp_path / "stub.py").write_text(STUB)
    plan = {"targets": targets, "admission": {"started": True, "uncertain": []}}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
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
        (
            {
                "django": {"verdict": "run", "variants": {"core": {"run": "subset", "files": ["*"]}}},
                "llm_analytics": {"verdict": "run"},
            },
            ["django:core:*"],
            ["llm_analytics:*"],
        ),
    ],
    ids=["runs-nothing", "runs-a-subset-of-a-full-variant", "subset-file-named-like-the-whole-marker"],
)
def test_replay_reports_old_items_the_candidate_drops(
    model: Path, tmp_path: Path, targets: dict[str, Any], dropped: list[str], kept: list[str]
) -> None:
    report = Replay(model, stub_candidate(tmp_path, targets)).run(one_case(tmp_path, "model_file"))
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is False
    assert set(dropped) <= set(run["missing"])
    assert not set(kept) & set(run["missing"])


def test_replay_passes_a_superset_and_lists_its_extras(model: Path, tmp_path: Path) -> None:
    everything = {
        "verdict": "run",
        "variants": {variant: {"run": "full"} for variant in ("core", "temporal", "poe", "compat")},
    }
    targets = {unit: {"verdict": "run"} for unit in json.loads((CASES / "llms_txt.json").read_text())["units"]}
    report = Replay(model, stub_candidate(tmp_path, {**targets, "django": everything})).run(
        one_case(tmp_path, "llms_txt")
    )
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is True
    assert run["missing"] == []
    assert "surveys:*" in run["extras"]


def test_replay_counts_a_run_without_an_old_answer_as_executed_not_clean(model: Path, tmp_path: Path) -> None:
    everything = {
        "verdict": "run",
        "variants": {variant: {"run": "full"} for variant in ("core", "temporal", "poe", "compat")},
    }
    case = json.loads((CASES / "model_file.json").read_text())
    targets = {unit: {"verdict": "run"} for unit in case["units"]}
    cases = tmp_path / "cases"
    cases.mkdir()
    (cases / "model_file.json").write_text(json.dumps(case))
    (cases / "no_old.json").write_text(json.dumps({**case, "id": "no_old", "old": {}}))
    replay = Replay(model, stub_candidate(tmp_path, {**targets, "django": everything}))
    report = replay.run([Case(path) for path in sorted(cases.glob("*.json"))])
    summary = report["summary"]["simulated"]
    runs_per_case = 2 * len(replay.stages)
    assert (summary["cases_clean"], summary["cases_uncompared"]) == (1, 1)
    assert (summary["compared_runs"], summary["executed_only_runs"]) == (1, 2 * runs_per_case - 1)
    assert [case["clean"] for case in report["cases"]] == [True, False]


def test_fixture_cases_never_run_less_than_the_old_planner(model: Path) -> None:
    cases = [Case(path) for path in sorted(CASES.rglob("*.json"))]
    report = Replay(model, Candidate(DEFAULT_CANDIDATE)).run(cases)
    problems = [
        (case["id"], run["stage"], run["full_pass"], run.get("error") or run.get("missing"))
        for case in report["cases"]
        for run in case["runs"]
        if "error" in run or run.get("missing")
    ]
    assert problems == []
    assert [case["id"] for case in report["cases"] if not case["compared_runs"]] == []
    assert {case["id"]: case["floor"] for case in report["cases"] if case["floor"]} == {}


@pytest.mark.parametrize(
    "accepted,clean",
    [(["llm_analytics:*"], False), (["llm_analytics:*", "django:core:*", "django:temporal:*"], True)],
    ids=["other-missing-items-still-fail", "every-missing-item-accepted"],
)
def test_replay_accepts_only_the_missing_items_a_case_lists(
    model: Path, tmp_path: Path, accepted: list[str], clean: bool
) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    case["old"]["ready"] = {"units": ["llm_analytics"], "suites": {"django": {"core": "full", "temporal": "full"}}}
    case["accepted_missing"] = {"ready": dict.fromkeys(accepted, "a deliberate change")}
    cases = tmp_path / "cases"
    cases.mkdir()
    (cases / "model_file.json").write_text(json.dumps(case))
    (tmp_path / "no_floor.toml").write_text(
        "[stages]\neverything = []\nfull_plan = []\n[suites]\n[admission]\npaths = []\n"
    )
    replay = Replay(model, stub_candidate(tmp_path, {}), floor=SafetyFloor(tmp_path / "no_floor.toml"))
    report = replay.run([Case(cases / "model_file.json")])
    run = next(run for run in report["cases"][0]["runs"] if run.get("compared"))
    assert report["clean"] is clean
    assert set(run["accepted"]) == set(accepted)
    assert not set(run["missing"]) & set(accepted)


def refusing_planner(tmp_path: Path) -> list[str]:
    case = json.loads((CASES / "model_file.json").read_text())
    case["facts"]["skips"] = {"no_such_unit": "an operator typo the planner refuses"}
    (tmp_path / "model_file.json").write_text(json.dumps(case))
    return DEFAULT_CANDIDATE


def crashing_planner(tmp_path: Path) -> list[str]:
    shutil.copy(CASES / "model_file.json", tmp_path)
    (tmp_path / "crash.py").write_text(TRACEBACK_EXIT_2)
    return [sys.executable, str(tmp_path / "crash.py")]


def false_planner(tmp_path: Path) -> list[str]:
    shutil.copy(CASES / "model_file.json", tmp_path)
    return ["/usr/bin/false"]


@pytest.mark.parametrize(
    "make_candidate,fallback,fallback_runs,candidate_failures",
    [
        (false_planner, True, 0, 1),
        (crashing_planner, True, 0, 1),
        (refusing_planner, False, 0, 0),
        (refusing_planner, True, 1, 0),
    ],
    ids=["exit-1-with-fallback", "traceback-exit-2-with-fallback", "refusal-without-fallback", "refusal-with-fallback"],
)
def test_a_case_with_no_planned_run_never_passes(
    model: Path,
    tmp_path: Path,
    make_candidate: Callable[[Path], list[str]],
    fallback: bool,
    fallback_runs: int,
    candidate_failures: int,
) -> None:
    candidate = Candidate(make_candidate(tmp_path))
    replay = Replay(model, candidate, fallback=fallback)
    report = replay.run([Case(tmp_path / "model_file.json")])
    summary = report["summary"]["simulated"]
    runs = 2 * len(replay.stages)
    assert report["clean"] is False
    assert (summary["compared_runs"], summary["compared_clean_runs"]) == (0, 0)
    assert summary["fallback_runs"] == fallback_runs * runs
    assert summary["candidate_failures"] == candidate_failures * runs


@pytest.mark.parametrize("cases", ["empty", "missing", "simulated-only"])
def test_the_gate_fails_when_a_gate_tier_has_no_case(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: str
) -> None:
    directory = tmp_path / "cases"
    if cases != "missing":
        directory.mkdir()
    if cases == "simulated-only":
        shutil.copy(CASES / "model_file.json", directory)
    monkeypatch.setattr(sys, "argv", ["replay.py", "--model", str(model), "--cases", str(directory)])
    with pytest.raises(SystemExit) as exit_:
        replay.main()
    assert exit_.value.code == 1


@pytest.mark.parametrize(
    "field,name,message",
    [
        ("evidence", "../escaped.json", "not a plain file or directory name"),
        ("units", "../escaped", "not a plain file or directory name"),
        ("evidence", "c:escaped.json", "not a plain file or directory name"),
        ("units", "unit:stream", "not a plain file or directory name"),
        ("diff", "D\t../escaped.py", "no relative path inside the repo"),
        ("diff", "M\t/tmp/escaped.py", "no relative path inside the repo"),
    ],
)
def test_a_case_naming_a_path_outside_its_scratch_directory_is_refused(
    tmp_path: Path, field: str, name: str, message: str
) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    if field == "evidence":
        case["evidence"][name] = {"format": 1}
    else:
        case[field].append(name)
    path = tmp_path / "model_file.json"
    path.write_text(json.dumps(case))
    with pytest.raises(ValueError, match=message):
        Case(path)


@pytest.mark.parametrize("path", ["posthog/a\nb.py", "posthog/a\rb.py"], ids=["line-feed", "carriage-return"])
def test_a_recorded_path_with_a_line_break_reaches_the_planner_whole(model: Path, tmp_path: Path, path: str) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    case["diff"].append(f"A\t{path}")
    (tmp_path / "model_file.json").write_text(json.dumps(case))

    report = Replay(model, Candidate(DEFAULT_CANDIDATE)).run([Case(tmp_path / "model_file.json")])

    assert [run["error"] for run in report["cases"][0]["runs"] if "error" in run] == []


def test_a_unit_glob_outside_the_repo_is_refused(model: Path, tmp_path: Path) -> None:
    policy = json.loads(model.read_text())
    policy["units"]["glob"] = "../products/*"
    path = tmp_path / "model.json"
    path.write_text(json.dumps(policy))
    with pytest.raises(ValueError, match="no relative path inside the repo"):
        Replay(path, Candidate(DEFAULT_CANDIDATE))
