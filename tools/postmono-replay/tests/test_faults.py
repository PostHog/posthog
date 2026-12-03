import sys
import json
from pathlib import Path

import pytest

import faults
from faults import DEFAULT_CANDIDATE, FaultInjection, Picker
from replay import Case

HERE = Path(__file__).parent
CASES = HERE.parent / "cases"
CONFIG = HERE.parents[2] / "postmono.toml"
# Runs everything, except that an unreadable selector file defers django from ready to recovery, where it then
# leaves django unaffected.
DEFERS_TO_NOWHERE_STUB = """
import json, sys
from pathlib import Path
units = json.loads(open(sys.argv[1]).read())
root = Path(sys.argv[sys.argv.index("--root") + 1])
facts = json.loads(open(sys.argv[sys.argv.index("--facts") + 1]).read())
out = sys.argv[sys.argv.index("--out") + 1]
selector = root / "selection.postmono.json"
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


def test_broken_evidence_widens_and_broken_facts_write_no_plan() -> None:
    injection = FaultInjection(CONFIG, Picker(DEFAULT_CANDIDATE))
    case = Case(CASES / "isolated_contract_queue.json")
    assert set(case.data["evidence"]) == {"hoglint-evidence.json", "selection.postmono.json", "links.json"}
    assert injection.run_case(case) == []


def test_a_broken_file_may_not_defer_and_its_deferrals_must_land(tmp_path: Path) -> None:
    case = json.loads((CASES / "model_file.json").read_text())
    del case["graph_evidence"]
    (tmp_path / "case.json").write_text(json.dumps(case))
    (tmp_path / "units.json").write_text(json.dumps(case["units"]))
    (tmp_path / "stub.py").write_text(DEFERS_TO_NOWHERE_STUB)
    picker = Picker([sys.executable, str(tmp_path / "stub.py"), str(tmp_path / "units.json")])
    problems = FaultInjection(CONFIG, picker).run_case(Case(tmp_path / "case.json"))
    unreadable = [problem for problem in problems if "selection.postmono.json unreadable" in problem]
    assert any(
        "FLOOR ready full_pass=false: django is deferred to 'recovery', where it is unaffected" in p for p in unreadable
    )
    assert any("@ ready full_pass=false: NARROWER than the plan without the file" in p for p in unreadable)


@pytest.mark.parametrize("only", [None, "no-such-case"], ids=["empty-cases-dir", "only-selects-nothing"])
def test_faults_fail_when_no_case_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, only: str | None) -> None:
    (tmp_path / "cases").mkdir()
    if only:
        (tmp_path / "cases" / "model_file.json").write_text((CASES / "model_file.json").read_text())
    argv = ["faults.py", "--config", str(CONFIG), "--cases", str(tmp_path / "cases")]
    monkeypatch.setattr(sys, "argv", [*argv, "--only", only] if only else argv)
    with pytest.raises(SystemExit) as exit_:
        faults.main()
    assert exit_.value.code == 1
