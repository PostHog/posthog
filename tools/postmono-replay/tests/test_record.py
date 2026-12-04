import sys
import json
import zipfile
import subprocess
from pathlib import Path
from typing import Any

import pytest

import record
from old_planner import copy_old_scripts
from record import (
    ChangesLog,
    Checkout,
    DepotRun,
    DiscoverLog,
    EvidenceBuilder,
    Job,
    OldSide,
    Recorder,
    RecordError,
    Reproduction,
    RunFacts,
    linked_paths,
    trim_links,
)

CORE = "Django tests – Core (persons-on-events on, events schema legacy), Py 3.14.7, image (1/9)"
POE = "Django tests – Core (persons-on-events off, events schema legacy), Py 3.14.7, image (1/7)"
TEMPORAL = "Django tests – Temporal (persons-on-events off, events schema legacy), Py 3.14.7, image (1/3)"
COMPAT = "Django tests – Core compat (persons-on-events off, events schema legacy), Py 3.14.7, image (1/1)"
JSON_TARGETS = "Django tests – Core json-targets (persons-on-events on, events schema json), Py 3.14.7, image (1/1)"
MATRIX = [
    {"group": "a", "legs": [{"filters": "--filter=@posthog/products-feature-flags --filter=@posthog/products-demo"}]}
]


def depot_run(jobs: list[tuple[str, str, str]], sha: str = "abc") -> DepotRun:
    return DepotRun(
        "run",
        "2026-12-01T12:00:00Z",
        sha,
        [Job(key, f"ci-backend.yml:{key}", name, status) for key, name, status in jobs],
    )


def run_facts(telemetry: dict[str, Any], labels: list[str], depot_sha: str = "abc") -> RunFacts:
    result = {"telemetry": {"sha": "abc", **telemetry}, "matrix": [], "selection": {}}
    discover = DiscoverLog(f"noise\nResult: {json.dumps(result)}\n")
    changes = ChangesLog("Filter legacy = true\nFilter schema = false\n")
    return RunFacts(depot_run([], sha=depot_sha), discover, changes, labels)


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
    "selection,changed,kill_switch,expected",
    [
        (
            {"durations": {"total_seconds": 10}, "snob": {"status": "ok"}, "combined": {"segments": {"core": []}}},
            ["products/demo/backend/prompts/a.md"],
            False,
            {"status": "not_run", "sees_cascades": None},
        ),
        (
            {"durations": {"total_seconds": 0}, "snob": {"status": "ok"}, "combined": {"segments": {"core": ["t.py"]}}},
            ["posthog/a.py"],
            False,
            {"status": "failed", "sees_cascades": None},
        ),
        (
            {"durations": {"total_seconds": 0}, "snob": {"status": "ok"}, "combined": {"segments": {"core": []}}},
            ["products/demo/package.json"],
            False,
            {"status": "failed", "sees_cascades": None},
        ),
        (
            {
                "durations": {"total_seconds": 10},
                "snob": {"status": "error"},
                "combined": {"segments": {"core": ["t.py"]}},
            },
            ["posthog/a.py"],
            False,
            {"status": "ok", "sees_cascades": False},
        ),
        (
            {"durations": {"total_seconds": 10}, "snob": {"status": "error"}, "combined": {"segments": {"core": []}}},
            ["products/demo/backend/prompts/a.md"],
            False,
            {"status": "failed", "sees_cascades": None},
        ),
        (
            {
                "durations": {"total_seconds": 10},
                "snob": {"status": "ok"},
                "ast": {"full_run_reasons": ["a pattern"]},
                "combined": {"segments": {"core": []}},
            },
            ["products/demo/backend/__snapshots__/test_a.ambr"],
            False,
            {"status": "ok", "sees_cascades": True},
        ),
        (
            {
                "durations": {"total_seconds": 10},
                "snob": {"status": "ok"},
                "combined": {"segments": {"core": ["ee/api/test/test_hooks.py"]}},
            },
            ["ee/api/test/__snapshots__/test_hooks.ambr"],
            False,
            {"status": "ok", "sees_cascades": True},
        ),
        (
            {"durations": {"total_seconds": 10}, "snob": {"status": "ok"}, "combined": {"segments": {"core": []}}},
            ["products/demo/backend/prompts/a.md"],
            True,
            {"status": "disabled", "sees_cascades": None},
        ),
    ],
    ids=[
        "no-python-file-is-not-run",
        "missing-durations-is-failed",
        "missing-durations-without-python-is-failed-not-run",
        "failed-snob-is-blind-to-cascades",
        "failed-snob-without-python-is-failed-not-run",
        "full-run-request-without-python-stays-ok",
        "named-snapshot-sibling-without-python-stays-ok",
        "kill-switch-is-disabled-not-an-empty-answer",
    ],
)
def test_selector_artifact_never_reads_as_more_trusted_than_turbo_discover_treats_it(
    selection: dict[str, Any], changed: list[str], kill_switch: bool, expected: dict[str, Any], tmp_path: Path
) -> None:
    evidence = EvidenceBuilder(Checkout(tmp_path), {}).selector(selection, changed, kill_switch=kill_switch)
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
        ({"event_type": "pull_request", "queue_kick_state_read": False}, [], "recovery"),
        ({"event_type": "pull_request", "queue_gated_cascades_disabled": True}, [], "recovery"),
        ({"event_type": "pull_request"}, [], "ready"),
        ({"event_type": "schedule"}, [], "master"),
    ],
    ids=[
        "queue-heads-open-as-drafts",
        "draft-ranks-above-kill-switch",
        "kill-switch",
        "label",
        "rearmed",
        "kick-state-unread",
        "queue-gate-switch",
        "predates-kick-lookup",
        "cron",
    ],
)
def test_stage_follows_the_recorded_run(telemetry: dict[str, Any], labels: list[str], stage: str) -> None:
    assert run_facts(telemetry, labels).stage() == stage


def test_run_facts_refuse_a_log_that_names_another_commit_than_depot_ran() -> None:
    with pytest.raises(RecordError, match="names commit abc, but Depot's run tested def"):
        run_facts({"event_type": "pull_request"}, [], depot_sha="def")


@pytest.mark.parametrize(
    "log,refusal",
    [
        ("Result: {not json\n", "the discover log's Result line is not JSON"),
        ("Result: []\n", "the discover log's Result line is not a JSON object"),
        ('Result: {"telemetry": {}, "matrix": [], "selection": {}}\n', "the discover log's telemetry has no sha"),
        ('Result: {"telemetry": {"sha": "abc", "event_type": "push"}, "selection": {}}\n', "has no matrix list"),
    ],
    ids=["not-json", "not-an-object", "telemetry-without-sha", "no-matrix"],
)
def test_discover_log_refuses_a_result_it_cannot_read(log: str, refusal: str) -> None:
    with pytest.raises(RecordError, match=refusal):
        DiscoverLog(log)


def test_reproduction_env_keeps_the_operator_secrets_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "planted")
    monkeypatch.setenv("LC_ALL", "C")
    reproduction = Reproduction(tmp_path, Checkout(tmp_path))
    facts = run_facts({"event_type": "pull_request", "pr_number": 7}, [])

    env = reproduction.environment(facts, None)

    assert "GITHUB_TOKEN" not in env
    assert env["LC_ALL"] == "C"
    assert env["PATH"].startswith(f"{tmp_path / 'shims'}:")
    assert {env["GITHUB_SHA"], env["TURBO_SCM_BASE"]} == {"abc", "abc^1"}


class RecordingRun:
    def __init__(self, output: str) -> None:
        self.output = output
        self.calls: list[tuple[Path | None, dict[str, str] | None]] = []

    def __call__(self, command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        self.calls.append((cwd, env))
        if "--out" in command:
            Path(command[command.index("--out") + 1]).write_text(self.output)
        return self.output


GRAPH_OUTPUT = json.dumps({"status": "ok", "isolated": [], "watched": {}, "imports": {}})


@pytest.mark.parametrize(
    "call,output,runs_in_checkout",
    [
        (lambda reproduction, evidence, files: reproduction.hoglint_answer(), "{}", True),
        (lambda reproduction, evidence, files: evidence.graph(files, files, [], {"links": []}), GRAPH_OUTPUT, True),
        (lambda reproduction, evidence, files: evidence.schema_reach("abc^1"), '{"kind": "fallback"}', True),
        (lambda reproduction, evidence, files: evidence.links([], "a" * 40), '{"format": 1, "links": []}', False),
    ],
    ids=["hoglint-answer", "graph", "schema-reach", "links-reader"],
)
def test_every_command_on_the_checkout_runs_without_the_operator_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, call: Any, output: str, runs_in_checkout: bool
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "planted")
    fake = RecordingRun(output)
    monkeypatch.setattr(record, "run", fake)
    checkout = Checkout(tmp_path / "work")
    (checkout.path / ".github/scripts").mkdir(parents=True)
    (checkout.path / ".github/scripts/hoglint_run.py").write_text("")
    reproduction = Reproduction(tmp_path / "work", checkout)
    reproduction.capture.mkdir(parents=True)
    files = tmp_path / "answer.json"
    files.write_text("{}")

    call(reproduction, EvidenceBuilder(checkout, {}), files)

    [(cwd, env)] = fake.calls
    assert env is not None
    assert "GITHUB_TOKEN" not in env
    assert Path(cwd or Path.cwd()).resolve().is_relative_to(checkout.path.resolve()) == runs_in_checkout


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, files: dict[str, str], executable: bool = False, symlinks: dict[str, str] | None = None) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if executable:
            path.chmod(0o755)
    for name, target in (symlinks or {}).items():
        (repo / name).symlink_to(target)
    git(repo, "add", *files, *(symlinks or {}))
    git(repo, "commit", "-q", "-m", "change")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    # The operator's git config can sign commits or set hooks, so the repos read none of it.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    repo = tmp_path / "upstream"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "master")
    commit(repo, {".github/scripts/turbo-discover.js": "1", ".gitignore": ".venv/\n", "posthog/a.py": "1"})
    return repo


def clone(upstream: Path) -> Path:
    local = upstream.parent / "local"
    git(upstream.parent, "clone", "-q", str(upstream), str(local))
    git(local, "config", "core.hooksPath", ".husky")
    return local


class ReachedArtifacts(Exception):
    pass


class FakeDepotRun:
    def __init__(self, sha: str, telemetry: dict[str, Any]) -> None:
        self.sha = sha
        self.telemetry = telemetry
        self.real_run = record.run

    def __call__(self, command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        if command[0] != "depot":
            return self.real_run(command, cwd=cwd, env=env)
        if command[:3] == ["depot", "ci", "status"]:
            jobs = [
                {"job_id": f"{command[3]}/{key}", "job_key": f"ci-backend.yml:{key}", "status": "finished"}
                for key in ("turbo-discover", "changes")
            ]
            return json.dumps({"workflows": [{"workflow_path": "ci-backend.yml", "jobs": jobs}]})
        if command[:4] == ["depot", "ci", "run", "show"]:
            return json.dumps({"sha": self.sha, "created_at": "2026-12-01T12:00:00Z"})
        if command[:3] == ["depot", "ci", "logs"]:
            if command[3].endswith("/changes"):
                return "Filter legacy = true\nFilter schema = false\n"
            telemetry = {"sha": self.sha, "event_type": "push", **self.telemetry}
            result = {"telemetry": telemetry, "matrix": [], "selection": {}}
            return f"Result: {json.dumps(result)}\n"
        # The recorder downloads artifacts only after the checkout, so reaching them means the run was not refused.
        raise ReachedArtifacts()


@pytest.fixture
def revisions(upstream: Path) -> dict[str, str]:
    on_master = git(upstream, "rev-parse", "HEAD")
    git(upstream, "checkout", "-q", "-b", "pr")
    pr = commit(upstream, {".github/scripts/turbo-discover.js": "2"})
    git(upstream, "checkout", "-q", "-b", "other", "master")
    other = commit(upstream, {".github/scripts/turbo-discover.js": "3"})
    git(upstream, "checkout", "-q", "-b", "side", "master")
    merged_side = commit(upstream, {".github/scripts/turbo-discover.js": "4"})
    git(upstream, "checkout", "-q", "master")
    git(upstream, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    return {"on-master": on_master, "pr": pr, "other": other, "merged-side": merged_side}


def attempt_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, local: Path, sha: str, trusted: list[str], upstream: Path
) -> bool:
    monkeypatch.setattr(record, "run", FakeDepotRun(sha, {}))
    recorder = Recorder(tmp_path / "work", tmp_path / "out", trusted, repo_root=local, upstream_url=str(upstream))
    try:
        recorder.record("run")
    except RecordError as error:
        assert f"revision {sha} is not on the first-parent line of refs/postmono-record/master" in str(error)
        assert f"--trust-revision {sha} " in str(error)
        assert not recorder.checkout.path.exists()
        return False
    except ReachedArtifacts:
        assert git(recorder.checkout.path, "rev-parse", "HEAD") == sha
        return True
    raise AssertionError("the recorder neither refused the revision nor reached its artifacts")


@pytest.mark.parametrize(
    "revision,trusted,refused",
    [
        ("pr", [], True),
        ("pr", ["other"], True),
        ("pr", ["pr"], False),
        ("on-master", [], False),
        ("merged-side", [], True),
    ],
    ids=["not-on-master", "trust-names-another-revision", "trusted-revision", "master-revision", "second-parent-only"],
)
def test_recorder_checks_out_only_a_revision_on_master_or_one_the_operator_trusts(
    monkeypatch: pytest.MonkeyPatch,
    upstream: Path,
    revisions: dict[str, str],
    tmp_path: Path,
    revision: str,
    trusted: list[str],
    refused: bool,
) -> None:
    trusted_revisions = [revisions[name] for name in trusted]
    checked_out = attempt_record(
        monkeypatch, tmp_path, clone(upstream), revisions[revision], trusted_revisions, upstream
    )

    assert checked_out != refused


def test_a_tag_named_origin_master_does_not_make_a_revision_reviewed(
    monkeypatch: pytest.MonkeyPatch, upstream: Path, revisions: dict[str, str], tmp_path: Path
) -> None:
    local = clone(upstream)
    git(local, "tag", "origin/master", revisions["pr"])

    assert not attempt_record(monkeypatch, tmp_path, local, revisions["pr"], [], upstream)


def test_a_fork_master_does_not_make_a_revision_reviewed(
    monkeypatch: pytest.MonkeyPatch, upstream: Path, tmp_path: Path
) -> None:
    fork = upstream.parent / "fork"
    git(upstream.parent, "clone", "-q", str(upstream), str(fork))
    on_fork_master = commit(fork, {".github/scripts/turbo-discover.js": "fork"})

    assert not attempt_record(monkeypatch, tmp_path, clone(fork), on_fork_master, [], upstream)


def test_a_master_revision_that_landed_after_the_clone_is_reviewed(
    monkeypatch: pytest.MonkeyPatch, upstream: Path, tmp_path: Path
) -> None:
    local = clone(upstream)
    landed = commit(upstream, {"posthog/a.py": "2"})

    assert attempt_record(monkeypatch, tmp_path, local, landed, [], upstream)


@pytest.mark.parametrize(
    "depot_sha,telemetry,refusal",
    [
        ("--upload-pack=touch planted", {}, "names '--upload-pack=touch planted', which is not a full commit SHA"),
        ("abc", {}, "names 'abc', which is not a full commit SHA"),
        (None, {"pr_number": "7"}, "names '7' as the PR number, which is not a number"),
    ],
    ids=["option-as-sha", "short-sha", "pr-number-not-an-int"],
)
def test_recorder_refuses_run_records_it_cannot_trust_before_any_checkout(
    monkeypatch: pytest.MonkeyPatch,
    upstream: Path,
    tmp_path: Path,
    depot_sha: str | None,
    telemetry: dict[str, Any],
    refusal: str,
) -> None:
    sha = depot_sha or git(upstream, "rev-parse", "HEAD")
    monkeypatch.setattr(record, "run", FakeDepotRun(sha, telemetry))
    recorder = Recorder(tmp_path / "work", tmp_path / "out", [], repo_root=clone(upstream), upstream_url=str(upstream))

    with pytest.raises(RecordError, match=refusal):
        recorder.record("run")
    assert not recorder.checkout.path.exists()


@pytest.mark.parametrize("first", ["pr", "base"], ids=["worktree-add", "checkout-of-a-reused-worktree"])
def test_checking_out_a_revision_runs_none_of_its_hooks(upstream: Path, tmp_path: Path, first: str) -> None:
    base = git(upstream, "rev-parse", "HEAD")
    marker = tmp_path / "hook-ran"
    revision = commit(upstream, {".husky/post-checkout": f"#!/bin/sh\ntouch {marker}\n"}, executable=True)
    checkout = Checkout(tmp_path / "work", repo_root=clone(upstream))

    checkout.at(revision if first == "pr" else base)
    checkout.at(revision)

    assert (checkout.path / ".husky/post-checkout").exists()
    assert not marker.exists()


@pytest.mark.parametrize("as_symlink", [False, True], ids=["committed-directory", "committed-symlink"])
def test_checkout_holds_no_turbo_binary_for_turbo_discover_to_prefer(
    upstream: Path, tmp_path: Path, as_symlink: bool
) -> None:
    if as_symlink:
        commit(upstream, {"vendor/modules/.bin/turbo": "#!/bin/sh\n"}, executable=True)
        revision = commit(upstream, {}, symlinks={"node_modules": "vendor/modules"})
    else:
        revision = commit(upstream, {"node_modules/.bin/turbo": "#!/bin/sh\n"}, executable=True)
    checkout = Checkout(tmp_path / "work", repo_root=clone(upstream))

    checkout.at(revision)

    assert not (checkout.path / "node_modules").exists()
    assert not (checkout.path / "node_modules").is_symlink()


@pytest.mark.parametrize("leftover", ["posthog/leftover.py", ".venv/bin/python"], ids=["untracked", "ignored"])
def test_checkout_removes_files_an_earlier_run_left(upstream: Path, tmp_path: Path, leftover: str) -> None:
    base = git(upstream, "rev-parse", "HEAD")
    checkout = Checkout(tmp_path / "work", repo_root=clone(upstream))
    checkout.at(base)
    (checkout.path / leftover).parent.mkdir(parents=True, exist_ok=True)
    (checkout.path / leftover).write_text("left behind")

    checkout.at(base)

    assert not (checkout.path / leftover).exists()


@pytest.mark.parametrize(
    "layout", ["inside-another-repo", "separate-clone", "main-worktree", "linked-worktree", "symlink-to-own-worktree"]
)
def test_checkout_refuses_to_reuse_a_checkout_it_did_not_add(upstream: Path, tmp_path: Path, layout: str) -> None:
    base = git(upstream, "rev-parse", "HEAD")
    if layout == "linked-worktree":
        local = clone(upstream)
        workdir = tmp_path / "work"
        other = workdir / "wt"
        git(local, "worktree", "add", "--quiet", "--detach", str(other), base)
    elif layout == "symlink-to-own-worktree":
        local = clone(upstream)
        own = Checkout(tmp_path / "own", repo_root=local)
        own.at(base)
        workdir, other = tmp_path / "work", own.path
        workdir.mkdir()
        (workdir / "wt").symlink_to(own.path)
    elif layout == "inside-another-repo":
        local = clone(upstream)
        (local / "nested" / "wt").mkdir(parents=True)
        workdir, other = local / "nested", local
    elif layout == "separate-clone":
        local = clone(upstream)
        workdir, other = tmp_path / "work", tmp_path / "work" / "wt"
        git(upstream.parent, "clone", "-q", str(upstream), str(other))
    else:
        workdir = tmp_path / "work"
        local = other = workdir / "wt"
        git(upstream.parent, "clone", "-q", str(upstream), str(local))
    (other / "keep.txt").write_text("the other checkout's untracked file")
    checkout = Checkout(workdir, repo_root=local)

    with pytest.raises(RecordError, match="is not a worktree this tool added to"):
        checkout.at(base)
    assert (other / "keep.txt").exists()


def test_checkout_diff_keeps_a_carriage_return_in_a_path(upstream: Path, tmp_path: Path) -> None:
    base = git(upstream, "rev-parse", "HEAD")
    head = commit(upstream, {"posthog/a\rb.py": "1"})
    checkout = Checkout(tmp_path / "work", repo_root=clone(upstream))
    checkout.at(head)

    assert checkout.diff(base, head) == ["A\tposthog/a\rb.py"]


def test_checkout_refuses_a_revision_that_commits_a_durations_file_as_a_directory(
    upstream: Path, tmp_path: Path
) -> None:
    revision = commit(upstream, {".test_durations/a": "1"})
    checkout = Checkout(tmp_path / "work", repo_root=clone(upstream))

    with pytest.raises(RecordError, match="commits .test_durations as a directory"):
        checkout.at(revision)


class FakeDepotCli:
    def __init__(self, members: list[tuple[str, int]] | None) -> None:
        self.members = members

    def __call__(self, command: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        if command[:4] == ["depot", "ci", "artifacts", "list"]:
            return json.dumps({"artifacts": [{"name": "test-durations-plan", "attempt": 1, "artifact_id": "a1"}]})
        output_file = Path(command[command.index("--output-file") + 1])
        if self.members is None:
            output_file.write_text("not a zip archive")
            return ""
        with zipfile.ZipFile(output_file, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, size in self.members:
                archive.writestr(name, "x" * size)
        return ""


@pytest.mark.parametrize(
    "members,refusal",
    [
        ([(".test_durations", 10), ("../../.bashrc", 10)], "holds ../../.bashrc, which the recorder does not read"),
        ([(".test_durations", 10), (".test_durations", 10)], "holds a member twice"),
        ([(".test_durations", 101)], "is over 100 bytes"),
        ([(".test_durations", 60), (".test_durations.core", 60)], "unpacks to more than 100 bytes"),
        (None, "test-durations-plan.zip is not a readable zip archive"),
        ([(".test_durations", 10), (".test_durations.core", 10)], None),
    ],
    ids=[
        "unexpected-member",
        "duplicate-member",
        "oversized-member",
        "oversized-archive",
        "not-a-zip",
        "expected-members",
    ],
)
@pytest.mark.filterwarnings("ignore:Duplicate name")
def test_artifact_download_unpacks_only_the_files_the_recorder_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, members: list[tuple[str, int]] | None, refusal: str | None
) -> None:
    monkeypatch.setattr(record, "run", FakeDepotCli(members))
    monkeypatch.setattr(record, "MAX_MEMBER_BYTES", 100)
    monkeypatch.setattr(record, "MAX_ARTIFACT_BYTES", 100)
    depot = depot_run([])

    if refusal is None:
        unpacked = depot.download("test-durations-plan", tmp_path)
        assert unpacked is not None
        assert sorted(path.name for path in unpacked.iterdir()) == [".test_durations", ".test_durations.core"]
        return
    with pytest.raises(RecordError, match=refusal):
        depot.download("test-durations-plan", tmp_path)
    assert not (tmp_path / "test-durations-plan").exists()


@pytest.mark.parametrize(
    "changed,expected",
    [
        (["shared/vendor/api.py"], {"products/alpha/backend/vendor/api.py"}),
        (["shared/rules.json"], {"products/alpha/backend/rules.json"}),
        (["shared"], {"products/alpha/backend/vendor", "products/alpha/backend/rules.json"}),
        (["shared/other.py"], set()),
    ],
    ids=["file-under-a-directory-link", "file-link", "directory-above-both-targets", "no-link-reaches"],
)
def test_linked_paths_name_the_path_postmono_places_a_change_at(changed: list[str], expected: set[str]) -> None:
    links = {
        "format": 1,
        "links": [
            {"link": "products/alpha/backend/vendor", "target": "shared/vendor"},
            {"link": "products/alpha/backend/rules.json", "target": "shared/rules.json"},
        ],
    }
    assert linked_paths(links, changed) == expected


def test_trim_links_keeps_every_pair_a_changed_path_reaches() -> None:
    links = {
        "format": 1,
        "links": [
            {"link": "products/alpha/backend/vendor", "target": "shared/vendor"},
            {"link": "products/alpha/backend/rules.json", "target": "shared/rules.json"},
            {"link": "products/beta/CLAUDE.md", "target": "products/beta/AGENTS.md"},
            {"link": "products/gamma/seed.json", "target": "shared/data/seed.json"},
        ],
    }
    # A file under a directory target, a file target, and a deleted directory above a target reach their pairs. A
    # path that only shares a prefix with a target reaches nothing.
    changed = ["shared/vendor/api.py", "products/beta/AGENTS.md", "shared/data", "shared/rules.json.bak"]

    assert trim_links(links, changed) == {
        "format": 1,
        "links": [
            {"link": "products/alpha/backend/vendor", "target": "shared/vendor"},
            {"link": "products/beta/CLAUDE.md", "target": "products/beta/AGENTS.md"},
            {"link": "products/gamma/seed.json", "target": "shared/data/seed.json"},
        ],
    }


@pytest.mark.parametrize(
    "graph,complete,imports",
    [
        ({"alpha": [], "beta": ["alpha"]}, True, {"beta": ["alpha"]}),
        (None, False, {}),
    ],
    ids=["format-2-answer", "unreadable-graph-widens"],
)
def test_graph_evidence_reads_the_answer_with_the_revisions_own_code(
    tmp_path: Path, graph: dict[str, list[str]] | None, complete: bool, imports: dict[str, list[str]]
) -> None:
    checkout = Checkout(tmp_path / "work")
    copy_old_scripts(record.REPO_ROOT, checkout.path / ".github/scripts")
    groups = {
        "alpha": {
            "passes": True,
            "watched": {"products/alpha/backend/facade/api.py": "facade"},
            "closure": ["products/alpha/backend/facade/api.py", "products/alpha/backend/logic.py"],
        },
        "beta": {"passes": False, "watched": {}, "closure": ["products/beta/backend/facade/api.py"]},
    }
    watched = tmp_path / "watched.json"
    watched.write_text(json.dumps({"format": 2, "complete": True, "groups": groups, "graph": graph}))

    evidence = EvidenceBuilder(checkout, {}).graph(
        watched, tmp_path / "map.json", ["products/alpha/backend/logic.py"], {"links": []}
    )

    assert evidence == {
        "format": 1,
        "complete": complete,
        "covers": ["**/*.py"],
        "units": {
            "alpha": {"isolated": True, "watched": ["products/alpha/backend/logic.py"]},
            "beta": {"isolated": False, "watched": []},
        },
        "imports": imports,
    }


@pytest.mark.parametrize("run", ["../escaped", "/tmp/escaped", ".."])
def test_recorder_refuses_a_run_id_that_is_no_plain_name(
    run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["record.py", run, "--workdir", str(tmp_path / "work"), "--out", str(tmp_path)])
    with pytest.raises(SystemExit) as exit_:
        record.main()
    assert exit_.value.code == 2
    assert not (tmp_path / "work").exists()
