import os
import sys
import json
import time
import types
import argparse
import subprocess
from pathlib import Path
from typing import Any

import pytest

import hoglint_hook_telemetry
from parameterized import parameterized

# Reports shaped after `hoglint help json` (format 1), cut down to the keys the script reads.
FACADE = "products.visual_review.backend.facade.contracts"
CONTRACTS = "products/visual_review/backend/facade/contracts.py"
BLOCKING_FINDING = {
    "rule": "contracts-no-django",
    "status": "new",
    "blocking": True,
    "staged": True,
    "identity": [FACADE, "django.db"],
    "message": f"{FACADE} imports django.db",
    "path": CONTRACTS,
    "line": 12,
    "module": FACADE,
    "owners": ["team-devex"],
}
STAGED_ADVISORY = {
    "rule": "public-surface",
    "status": "advisory",
    "blocking": False,
    "staged": True,
    "identity": ["products.visual_review.backend.logic.probe", "products.billing.backend.models.Invoice"],
    "message": "probe names Invoice",
    "path": "products/visual_review/backend/logic/probe.py",
    "line": 3,
    "module": "products.visual_review.backend.logic.probe",
    "owners": ["team-devex"],
}
MASTER_ADVISORY = {**STAGED_ADVISORY, "staged": False, "path": "posthog/other.py"}
BLOCKING_UNKNOWN = {
    "rule": "dynamic-imports",
    "key": "products.visual_review.backend.logic.probe|dynamic-import|",
    "cause": "introduced",
    "blocking": True,
    "staged": True,
    "reason": "dynamic-import '' did not resolve",
    "path": "products/visual_review/backend/logic/probe.py",
    "line": 9,
}


def check_report(
    findings: list[dict[str, Any]],
    unknowns: tuple[dict[str, Any], ...] = (),
    outside: int = 0,
    ledger_added: int = 0,
) -> dict[str, Any]:
    return {
        "format": 1,
        "command": "check",
        "findings": findings,
        "unknowns": list(unknowns),
        "problems": [{"kind": "ledger-growth", "blocking": True}] if ledger_added else [],
        "lines": {
            "outside": {"findings": outside, "problems": 0},
            "staged": {"ledger": {"added": ledger_added, "removed": 0}, "exceptions": {"added": 1, "removed": 0}},
        },
    }


def git_in(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=dev@example.com", "-c", "user.name=dev", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git_in(tmp_path, "init", "-q")
    (tmp_path / "a.py").write_text("a = 1\n")
    git_in(tmp_path, "add", "a.py")
    git_in(tmp_path, "commit", "-q", "-m", "base")
    (tmp_path / "b.py").write_text("b = 1\n")
    git_in(tmp_path, "add", "b.py")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def properties_of(
    repo: Path,
    report: dict[str, Any] | str,
    status: int,
    hook: str = "pre-commit",
    warm_outcome: str | None = None,
    warm_waited_s: str | None = None,
) -> dict[str, Any]:
    path = repo / "hoglint.json"
    path.write_text(report if isinstance(report, str) else json.dumps(report))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    args = argparse.Namespace(
        report=path,
        hook=hook,
        status=status,
        base=head,
        head=head,
        started_ns="",
        could_not_run=None,
        warm_outcome=warm_outcome,
        warm_waited_s=warm_waited_s,
    )
    return hoglint_hook_telemetry.run_properties(args)


class TestRunProperties:
    NOTHING = {
        "surface": "hook",
        "duration_ms": None,
        "blocking_rules": {},
        "advisory_rules": {},
        "blocking_problems": {},
        "unknown_count": 0,
        "owners": [],
        "outside_findings": 0,
        "outside_problems": 0,
        "ledger_lines_added": 0,
        "exceptions_added": 1,
        "staged_file_count": 1,
    }

    # pytest's parametrize, because parameterized does not pass pytest fixtures.
    @pytest.mark.parametrize(
        "report, status, expected",
        [
            (
                check_report([BLOCKING_FINDING, STAGED_ADVISORY, MASTER_ADVISORY], (BLOCKING_UNKNOWN,)),
                1,
                {
                    "outcome": "blocked",
                    "blocking_rules": {"contracts-no-django": 1, "dynamic-imports": 1},
                    "advisory_rules": {"public-surface": 1},
                    "unknown_count": 1,
                    "owners": ["team-devex"],
                },
            ),
            (
                check_report([], ledger_added=2),
                1,
                {"outcome": "blocked", "ledger_lines_added": 2, "blocking_problems": {"ledger-growth": 1}},
            ),
            (
                check_report([MASTER_ADVISORY], outside=3),
                0,
                {"outcome": "passed_with_findings", "outside_findings": 3},
            ),
            (check_report([MASTER_ADVISORY]), 0, {"outcome": "clean"}),
        ],
        ids=[
            "a_blocking_finding_unknown_and_staged_advisory_row",
            "new_ledger_debt",
            "findings_off_the_staged_lines",
            "nothing_new",
        ],
    )
    def test_the_pre_commit_event_names_rules_owners_and_counts_of_what_blocks(
        self, report: dict[str, Any], status: int, expected: dict[str, Any], repo: Path
    ) -> None:
        properties = properties_of(repo, report, status)
        fingerprints = properties.pop("fingerprints")
        assert properties == {**self.NOTHING, "hoglint_status": status, **expected}
        assert len(fingerprints) == sum(expected.get("blocking_rules", {}).values())
        assert CONTRACTS not in json.dumps(properties) + json.dumps(fingerprints)

    @pytest.mark.parametrize("text, status", [("hoglint: could not start", 3), ("", 2)], ids=["not_json", "empty"])
    def test_a_report_it_cannot_read_still_sends_the_exit(self, text: str, status: int, repo: Path) -> None:
        properties = properties_of(repo, text, status)
        assert properties["outcome"] == "report_unreadable"
        assert properties["hoglint_status"] == status

    def test_the_pre_push_event_counts_failing_sections_and_the_head_check_once(self, repo: Path) -> None:
        report = {
            "format": 1,
            "command": "compare",
            "counts": {"findings_new": 2, "ledger_lines_added": 1},
            "sections": {
                "code_growth": {
                    "fails": True,
                    "items": [
                        {"rule": BLOCKING_FINDING["rule"], "key": [FACADE]},
                        {"rule": "facade-bypass", "key": ["products.billing.backend.logic.Invoice"]},
                    ],
                },
                "findings_new": {
                    "fails": False,
                    "items": [
                        {"rule": "public-surface", "identity": STAGED_ADVISORY["identity"]},
                        {"rule": BLOCKING_FINDING["rule"], "identity": BLOCKING_FINDING["identity"]},
                    ],
                },
                "touched_debt": {"fails": False, "items": [{"rule": "facade-bypass", "identity": ["x", "y"]}]},
            },
            "check": {
                "findings": [{**BLOCKING_FINDING, "staged": None}],
                "unknowns": [],
                "problems": [],
                "rules": {"public-surface": {"advisory": True}, "contracts-no-django": {"advisory": False}},
            },
        }
        properties = properties_of(repo, report, 1, hook="pre-push")
        assert properties["outcome"] == "blocked"
        assert properties["blocking_rules"] == {"contracts-no-django": 1, "facade-bypass": 1}
        assert properties["advisory_rules"] == {"public-surface": 1}
        assert properties["owners"] == ["team-devex"]
        assert properties["ledger_lines_added"] == 1
        assert properties["findings_new"] == 2
        assert properties["exceptions_added"] is None

    # pytest's parametrize, because parameterized does not pass pytest fixtures.
    @pytest.mark.parametrize(
        "base_source, head_source, expected",
        [
            ("the stored summary hoglint-summary-p8-aa", "the stored summary hoglint-summary-p8-bb", (True, True)),
            ("no stored summary was found for hoglint-summary-p8-aa, so the full base scan ran", "", (False, False)),
            (
                "the stored summary hoglint-summary-p8-aa lacks this rename's couplings, so the full base scan ran",
                "the stored summary hoglint-summary-p8-bb",
                (False, True),
            ),
            ("", "", (None, False)),
            ("the base was read from a cache", "a summary from somewhere else", (None, None)),
        ],
        ids=["both_stored", "both_scanned", "stored_base_lacks_couplings", "base_predates_hoglint", "reworded"],
    )
    def test_the_pre_push_event_says_which_summaries_came_from_the_store(
        self, base_source: str, head_source: str, expected: tuple[bool | None, bool | None], repo: Path
    ) -> None:
        report = {"format": 1, "command": "compare", "base": {"source": base_source}, "head": {"source": head_source}}
        properties = properties_of(repo, report, 0, hook="pre-push")
        assert (properties["base_from_store"], properties["head_from_store"]) == expected

    # The outcome file is written inside the dev sandbox, so a value of the wrong form reads as None.
    @pytest.mark.parametrize(
        "outcome, waited, expected",
        [
            (
                '{"trigger": "post-merge", "status": "0", "seconds": 41, "ended_at": RECENT}',
                "12",
                {"warm_trigger": "post-merge", "warm_status": "0", "warm_seconds": 41, "warm_waited_s": 12},
            ),
            (
                '{"trigger": "post-checkout", "status": "timeout", "seconds": 300, "ended_at": RECENT}',
                "0",
                {"warm_trigger": "post-checkout", "warm_status": "timeout", "warm_seconds": 300, "warm_waited_s": 0},
            ),
            (
                None,
                "0",
                {"warm_trigger": None, "warm_status": None, "warm_seconds": None, "warm_waited_s": 0},
            ),
            (
                '{"trigger": "pre-commit", "status": "../x", "seconds": true, "ended_at": "soon"}',
                "",
                {"warm_trigger": None, "warm_status": None, "warm_seconds": None, "warm_waited_s": None},
            ),
            (
                '{"trigger": "post-merge", "status": "0", "seconds": 1, "ended_at": 1, "pad": "' + "x" * 2000 + '"}',
                "3",
                {"warm_trigger": None, "warm_status": None, "warm_seconds": None, "warm_waited_s": 3},
            ),
            (
                '{"trigger": "post-merge", "status": "256", "seconds": 1000000000, "ended_at": 99999999999}',
                "99999",
                {"warm_trigger": "post-merge", "warm_status": None, "warm_seconds": None, "warm_waited_s": None},
            ),
        ],
        ids=[
            "warmed_after_merge",
            "warm_timed_out",
            "no_warm",
            "tampered_values",
            "oversized_file",
            "implausible_numbers",
        ],
    )
    def test_the_pre_push_event_carries_the_merge_base_warm(
        self, outcome: str | None, waited: str, expected: dict[str, Any], repo: Path, tmp_path: Path
    ) -> None:
        path = tmp_path / "warm.outcome"
        if outcome is not None:
            path.write_text(outcome.replace("RECENT", str(int(time.time()) - 60)))
        report = {"format": 1, "command": "compare", "base": {"source": ""}, "head": {"source": ""}}
        properties = properties_of(repo, report, 0, hook="pre-push", warm_outcome=str(path), warm_waited_s=waited)
        assert {key: properties[key] for key in expected} == expected
        assert (properties["warm_age_s"] is None) == (expected["warm_seconds"] is None)

    @pytest.mark.parametrize("kind", ["fifo", "symlink"])
    def test_a_pipe_or_link_at_the_outcome_path_is_not_read(self, kind: str, repo: Path, tmp_path: Path) -> None:
        path = tmp_path / "warm.outcome"
        if kind == "fifo":
            os.mkfifo(path)
        else:
            target = tmp_path / "elsewhere"
            target.write_text('{"trigger": "post-merge", "status": "0", "seconds": 1, "ended_at": 1}')
            path.symlink_to(target)
        report = {"format": 1, "command": "compare", "base": {"source": ""}, "head": {"source": ""}}
        properties = properties_of(repo, report, 0, hook="pre-push", warm_outcome=str(path), warm_waited_s="0")
        assert properties["warm_trigger"] is None

    def test_a_finding_has_one_fingerprint_in_both_hooks_wherever_its_line_is(self, repo: Path) -> None:
        moved = {**BLOCKING_FINDING, "line": 400, "message": f"{FACADE} imports django.db at line 400"}
        commit = properties_of(repo, check_report([BLOCKING_FINDING]), 1)
        moved_commit = properties_of(repo, check_report([moved]), 1)
        push = properties_of(
            repo,
            {
                "sections": {
                    "code_growth": {"fails": True, "items": [{"rule": BLOCKING_FINDING["rule"], "key": [FACADE]}]}
                },
                "check": {"findings": [{**BLOCKING_FINDING, "staged": None, "line": 7}]},
            },
            1,
            hook="pre-push",
        )
        assert commit["fingerprints"] == moved_commit["fingerprints"] == push["fingerprints"]
        assert len(commit["fingerprints"]) == 1


class TestHookContract:
    @pytest.mark.parametrize("dry_run", ["", "1"], ids=["sends", "dry_run"])
    def test_a_telemetry_failure_never_changes_the_hook_exit(
        self, dry_run: str, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = repo / "hoglint.json"
        report.write_text(json.dumps(check_report([BLOCKING_FINDING])))
        monkeypatch.setenv(hoglint_hook_telemetry.DRY_RUN_ENV, dry_run)
        monkeypatch.setattr(sys, "argv", ["hoglint_hook_telemetry.py", str(report), "--status", "1"])

        def fail(*_args: object) -> None:
            raise MemoryError

        monkeypatch.setattr(hoglint_hook_telemetry, "start_sender", fail)
        monkeypatch.setattr(hoglint_hook_telemetry, "event_properties", fail)
        assert hoglint_hook_telemetry.main() == 0

    # pytest's parametrize, because parameterized does not pass pytest fixtures.
    @pytest.mark.parametrize(
        "argv, expected",
        [
            (
                ["--could-not-run", "not_installed"],
                {"could_not_run_reason": "not_installed", "hoglint_pinned": None, "hoglint_found": None},
            ),
            (
                ["--could-not-run", "version_mismatch", "--pinned", "0.3.6", "--found", "0.3.3"],
                {"could_not_run_reason": "version_mismatch", "hoglint_pinned": "0.3.6", "hoglint_found": "0.3.3"},
            ),
            (
                ["--hook", "pre-push", "--could-not-run", "no_merge_base", "--pinned", "0.3.6", "--ref", "HEAD"],
                {"could_not_run_reason": "no_merge_base", "hoglint_pinned": "0.3.6", "staged_file_count": None},
            ),
        ],
        ids=["no_hoglint", "stale_hoglint", "push_without_merge_base"],
    )
    def test_a_hook_that_never_started_hoglint_sends_why(
        self,
        argv: list[str],
        expected: dict[str, Any],
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv(hoglint_hook_telemetry.DRY_RUN_ENV, "1")
        monkeypatch.setattr(sys, "argv", ["hoglint_hook_telemetry.py", *argv])
        assert hoglint_hook_telemetry.main() == 0
        event = json.loads(capsys.readouterr().err.splitlines()[-1].split("not sent: ", 1)[1])
        assert event["outcome"] == "could_not_run"
        assert {key: event[key] for key in expected} == expected

    @parameterized.expand(
        [
            ("developer_did_not_opt_out", "pre-commit", "", None),
            ("developer_opted_out", "pre-commit", "1", "1"),
            ("pre_push", "pre-push", "", None),
        ]
    )
    def test_the_sender_keeps_the_developers_opt_out_and_names_its_hook(
        self, _name: str, hook: str, developer_value: str, expected: str | None
    ) -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("POSTHOG_TELEMETRY_OPT_OUT", "1")
            env = hoglint_hook_telemetry.sender_env(hook, developer_value)
        assert env.get("POSTHOG_TELEMETRY_OPT_OUT") == expected
        assert env["HOGLI_GIT_HOOK"] == hook


class TestTelemetrySender:
    RAW_FINGERPRINT = "910b98787de0e8940def4d89512c6b45b29f958253bbc55a640e0842a62544cd"

    def sent_events(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, active: bool, pushed_ref: str | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        # The script tests run without hogli installed, so a stand-in for hogli's client records
        # what the child hands to it.
        sent: list[tuple[str, dict[str, Any]]] = []
        telemetry = types.SimpleNamespace(
            is_active=lambda: active,
            track=lambda event, properties: sent.append((event, properties)),
            flush=lambda timeout: None,
        )
        identity = types.SimpleNamespace(
            invocation_identity_properties=lambda: {"actor": "agent", "agent": "codex", "git_hook": "pre-push"}
        )
        monkeypatch.setitem(sys.modules, "hogli", types.SimpleNamespace(telemetry=telemetry))
        monkeypatch.setitem(sys.modules, "hogli.telemetry", telemetry)
        monkeypatch.setitem(sys.modules, "hogli_commands", types.SimpleNamespace(telemetry_props=identity))
        monkeypatch.setitem(sys.modules, "hogli_commands.telemetry_props", identity)
        if not (tmp_path / ".git").exists():
            git_in(tmp_path, "init", "-q")
        monkeypatch.chdir(tmp_path)
        event: dict[str, Any] = {"outcome": "blocked", "fingerprints": [self.RAW_FINGERPRINT]}
        if pushed_ref is not None:
            event[hoglint_hook_telemetry.PUSHED_BRANCH] = hoglint_hook_telemetry.pushed_branch(pushed_ref)
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(read=lambda *_: json.dumps(event)))
        assert hoglint_hook_telemetry.send_telemetry() == 0
        return sent

    def test_nothing_is_sent_when_hogli_telemetry_is_not_active(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        assert self.sent_events(monkeypatch, tmp_path, active=False) == []

    def test_an_active_client_sends_one_run_with_who_ran_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        [(event, properties)] = self.sent_events(monkeypatch, tmp_path, active=True)
        assert event == "hoglint_run"
        assert properties["outcome"] == "blocked"
        assert properties["actor"] == "agent"
        assert properties["git_hook"] == "pre-push"
        assert len(str(properties["worktree_branch_key"])) == 16

    def test_a_push_groups_with_the_branch_it_pushes_and_never_sends_its_name(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        git_in(tmp_path, "init", "-q", "-b", "main")
        [(_, commit)] = self.sent_events(monkeypatch, tmp_path, active=True)
        keys = {}
        for ref in ["HEAD", "refs/heads/main", "refs/heads/feature", "HEAD@{1 minute ago}"]:
            [(_, push)] = self.sent_events(monkeypatch, tmp_path, active=True, pushed_ref=ref)
            assert hoglint_hook_telemetry.PUSHED_BRANCH not in push
            keys[ref] = push["worktree_branch_key"]
        assert keys["HEAD"] == keys["refs/heads/main"] == commit["worktree_branch_key"]
        assert len({keys["refs/heads/main"], keys["refs/heads/feature"], keys["HEAD@{1 minute ago}"]}) == 3

    # pytest's parametrize, because parameterized does not pass pytest fixtures.
    @pytest.mark.parametrize("left_behind", [None, b"", b"0123"], ids=["no_key_yet", "empty_key", "short_key"])
    def test_hashes_are_keyed_with_the_clones_secret_and_stay_stable_across_runs(
        self, left_behind: bytes | None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        git_in(tmp_path, "init", "-q")
        key_file = tmp_path / ".git" / hoglint_hook_telemetry.TELEMETRY_KEY_FILE
        if left_behind is not None:
            key_file.write_bytes(left_behind)
        [(_, first)] = self.sent_events(monkeypatch, tmp_path, active=True)
        [(_, second)] = self.sent_events(monkeypatch, tmp_path, active=True)
        [fingerprint] = first["fingerprints"]
        assert len(fingerprint) == 12
        assert not self.RAW_FINGERPRINT.startswith(fingerprint)
        assert second["fingerprints"] == first["fingerprints"]
        assert second["worktree_branch_key"] == first["worktree_branch_key"]
        assert len(key_file.read_bytes()) == hoglint_hook_telemetry.TELEMETRY_KEY_LENGTH
