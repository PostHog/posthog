import sys
import json
from pathlib import Path

import pytest

import faults
from faults import DEFAULT_CANDIDATE, CaseHistory, FaultInjection, Picker
from replay import Case, Policy

HERE = Path(__file__).parent
CASES = HERE.parent / "cases"
# Runs everything, except that an unreadable selector file defers django from ready to recovery, where it then
# leaves django unaffected.
DEFERS_TO_NOWHERE_STUB = """
import json, sys
from pathlib import Path
units = json.loads(open(sys.argv[1]).read())
evidence_dir = Path(sys.argv[sys.argv.index("--evidence-dir") + 1])
facts = json.loads(open(sys.argv[sys.argv.index("--facts") + 1]).read())
out = sys.argv[sys.argv.index("--out") + 1]
selector = evidence_dir / "selection.postmono.json"
unreadable = selector.exists() and selector.read_text() == "{not json"
django = {"verdict": "run", "variants": {v: {"run": "full"} for v in ("core", "temporal", "poe", "compat")}}
if unreadable and facts["stage"] == "ready":
    django = {"verdict": "deferred", "later": ["recovery"]}
if unreadable and facts["stage"] == "recovery":
    django = {"verdict": "unaffected"}
targets = {**{unit: {"verdict": "run"} for unit in units}, "django": django}
evidence = {"selector": {"status": "failed", "reason": "injected"}}
open(out, "w").write(json.dumps({"targets": targets, "evidence": evidence}))
"""

# Refuses every broken facts file on purpose, except that it crashes with a traceback on unreadable facts.
CRASHES_ON_UNREADABLE_FACTS_STUB = """
import json, sys, traceback
from pathlib import Path
facts_path = Path(sys.argv[sys.argv.index("--facts") + 1])
out = sys.argv[sys.argv.index("--out") + 1]
def refuse(reason):
    sys.stderr.write(f"postmono: {reason}\\n")
    sys.exit(2)
if not facts_path.exists():
    refuse("no facts file")
try:
    facts = json.loads(facts_path.read_text())
except ValueError:
    traceback.print_exc()
    sys.exit(CRASH_EXIT)
if not isinstance(facts, dict) or facts["stage"] == "no-such-stage":
    refuse("bad facts")
if not isinstance(facts["full_pass"], bool) or not isinstance(facts.get("skips", {}), dict):
    refuse("bad facts")
open(out, "w").write(json.dumps({"targets": {}, "evidence": {}}))
"""


def test_broken_evidence_widens_and_broken_facts_write_no_plan(model: Path) -> None:
    injection = FaultInjection(Picker(DEFAULT_CANDIDATE, Policy(model)))
    case = Case(CASES / "isolated_contract_queue.json")
    assert set(case.data["evidence"]) == {"hoglint-evidence.json", "selection.postmono.json", "links.json"}
    assert injection.run_case(case) == []


def test_a_broken_file_may_not_defer_and_its_deferrals_must_land(model: Path, tmp_path: Path) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    del case["graph_evidence"]
    (tmp_path / "case.json").write_text(json.dumps(case))
    (tmp_path / "units.json").write_text(json.dumps(case["units"]))
    (tmp_path / "stub.py").write_text(DEFERS_TO_NOWHERE_STUB)
    picker = Picker([sys.executable, str(tmp_path / "stub.py"), str(tmp_path / "units.json")], Policy(model))
    problems = FaultInjection(picker).run_case(Case(tmp_path / "case.json"))
    unreadable = [problem for problem in problems if "selection.postmono.json unreadable" in problem]
    assert any(
        "FLOOR ready full_pass=false: django is deferred to 'recovery', where it is unaffected" in p for p in unreadable
    )
    assert any("@ ready full_pass=false: NARROWER than the plan without the file" in p for p in unreadable)


@pytest.mark.parametrize("crash_exit", [1, 2], ids=["crash-exit", "traceback-on-no-plan-exit"])
def test_a_crash_on_broken_facts_is_not_a_refusal(model: Path, tmp_path: Path, crash_exit: int) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    del case["graph_evidence"]
    case["evidence"] = {}
    (tmp_path / "case.json").write_text(json.dumps(case))
    stub = CRASHES_ON_UNREADABLE_FACTS_STUB.replace("CRASH_EXIT", str(crash_exit))
    (tmp_path / "stub.py").write_text(stub)
    picker = Picker([sys.executable, str(tmp_path / "stub.py")], Policy(model))
    problems = FaultInjection(picker).run_case(Case(tmp_path / "case.json"))
    facts_problems = [problem for problem in problems if ": facts_" in problem]
    expected = f"model_file: facts_unreadable: wrote no plan but did not refuse with a reason (exit {crash_exit})"
    assert len(facts_problems) == 1
    assert facts_problems[0].startswith(expected)


@pytest.mark.parametrize("only", [None, "no-such-case"], ids=["empty-cases-dir", "only-selects-nothing"])
def test_faults_fail_when_no_case_runs(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, only: str | None
) -> None:
    (tmp_path / "cases").mkdir()
    if only:
        (tmp_path / "cases" / "model_file.json").write_text((CASES / "model_file.json").read_text())
    argv = ["faults.py", "--model", str(model), "--cases", str(tmp_path / "cases")]
    monkeypatch.setattr(sys, "argv", [*argv, "--only", only] if only else argv)
    with pytest.raises(SystemExit) as exit_:
        faults.main()
    assert exit_.value.code == 1


@pytest.mark.parametrize("status", ["M", "D"])
@pytest.mark.parametrize("escape", ["relative", "absolute", "windows-drive", "windows-separator"])
def test_case_history_writes_nothing_outside_its_repo(tmp_path: Path, status: str, escape: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n")
    file = {
        "relative": "../outside.txt",
        "absolute": str(outside),
        # On Windows a join reads these as a drive and as `..` segments, so they would leave the repo there.
        "windows-drive": "c:outside.txt",
        "windows-separator": "sub\\..\\..\\outside.txt",
    }[escape]
    assert CaseHistory().commit(repo, [f"{status}\t{file}"]) is None
    assert outside.read_text() == "keep\n"
