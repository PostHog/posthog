from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from hogli_commands import main_checkout
from hogli_commands.main_checkout import Outcome, Process, is_in_use, refresh


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, content: str, *, executable: bool = False) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    if executable:
        path.chmod(0o755)
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--no-verify", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


def _push(other: Path, *files: str) -> list[str]:
    shas = [_commit(other, name, f"{name} {index}") for index, name in enumerate(files)]
    _git(other, "push", "-q", "origin", "master")
    return shas


def _nobody() -> list[Process]:
    return []


@pytest.fixture
def checkouts(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "master", str(origin))
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _commit(other, "uv.lock", "v1")
    _git(other, "push", "-q", "origin", "master")
    main = tmp_path / "main"
    _git(tmp_path, "clone", "-q", str(origin), str(main))
    return main, other


def _on_feature_branch(main: Path) -> None:
    _git(main, "switch", "-q", "-c", "feature")


def _with_local_change(main: Path) -> None:
    (main / "uv.lock").write_text("edited")


def _with_unpushed_commit(main: Path) -> None:
    _commit(main, "notes.txt", "local")


def _ignore_local(main: Path, name: str) -> None:
    (main / ".git" / "info" / "exclude").write_text(f"{name}\n")
    (main / name).write_text("SECRET=local")


def _push_rename_onto_env(other: Path) -> None:
    _commit(other, "template.env", "EXAMPLE=1")
    _git(other, "mv", "template.env", ".env")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--no-verify", "-m", "rename")


@pytest.mark.parametrize(
    "setup, expected",
    [
        (_on_feature_branch, Outcome.OTHER_BRANCH),
        (_with_local_change, Outcome.LOCAL_CHANGES),
        (_with_unpushed_commit, Outcome.UNPUSHED_COMMITS),
    ],
    ids=["feature_branch", "local_change", "unpushed_commit"],
)
def test_refresh_leaves_a_checkout_with_pending_work_alone(
    checkouts: tuple[Path, Path], setup: Callable[[Path], None], expected: Outcome
) -> None:
    main, other = checkouts
    _push(other, "app.py")
    setup(main)
    head_before = _git(main, "rev-parse", "HEAD")

    _, outcome = refresh(main, processes=_nobody)

    assert outcome == expected
    assert _git(main, "rev-parse", "HEAD") == head_before


@pytest.mark.parametrize(
    "ignored, incoming",
    [
        (".env", lambda other: _push(other, ".env")),
        (".env", _push_rename_onto_env),
        ("cfgdir", lambda other: _push(other, "cfgdir/inner.txt")),
    ],
    ids=["added", "renamed_onto", "directory_over"],
)
def test_refresh_never_overwrites_an_ignored_local_file(
    checkouts: tuple[Path, Path], ignored: str, incoming: Callable[[Path], object]
) -> None:
    main, other = checkouts
    incoming(other)
    _git(other, "push", "-q", "origin", "master")
    _ignore_local(main, ignored)

    _, outcome = refresh(main, processes=_nobody)

    assert outcome == Outcome.LOCAL_FILES_IN_THE_WAY
    assert (main / ignored).read_text() == "SECRET=local"


def test_refresh_stops_before_a_lockfile_change_and_waits_there(checkouts: tuple[Path, Path]) -> None:
    main, other = checkouts
    before_lockfile, _, _ = _push(other, "app.py", "uv.lock", "later.py")

    state, first = refresh(main, processes=_nobody)
    _, second = refresh(main, processes=_nobody)

    assert state.behind_commits == 3
    assert (first, second) == (Outcome.REFRESHED_UNTIL_LOCKFILE_CHANGE, Outcome.BLOCKED_BY_LOCKFILE_CHANGE)
    assert _git(main, "rev-parse", "HEAD") == before_lockfile


def test_refresh_runs_no_hook_from_the_fetched_commits(checkouts: tuple[Path, Path], tmp_path: Path) -> None:
    main, other = checkouts
    marker = tmp_path / "hook-ran"
    _git(main, "config", "core.hooksPath", ".husky")
    _commit(other, ".husky/post-merge", f"#!/bin/sh\ntouch {marker}\n", executable=True)
    _git(other, "push", "-q", "origin", "master")

    _, outcome = refresh(main, processes=_nobody)

    assert outcome == Outcome.REFRESHED
    assert _git(main, "rev-parse", "HEAD") == _git(other, "rev-parse", "HEAD")
    assert not marker.exists()


def test_refresh_waits_for_a_process_in_the_checkout_but_not_for_one_in_a_nested_worktree(
    checkouts: tuple[Path, Path],
) -> None:
    main, other = checkouts
    _push(other, "app.py")
    nested = main / ".claude" / "worktrees" / "agent"
    _git(main, "worktree", "add", "-q", "--detach", str(nested))

    def dev_stack_in(cwd: Path) -> list[Process]:
        return [Process(pid=10, parent_pid=1, command="phrocs", cwd=cwd)]

    _, busy = refresh(main, processes=lambda: dev_stack_in(main / "frontend"))
    _, free = refresh(main, processes=lambda: dev_stack_in(nested / "frontend"))

    assert (busy, free) == (Outcome.IN_USE, Outcome.REFRESHED)


def test_refresh_leaves_a_branch_alone_that_someone_switched_to_during_the_check(
    checkouts: tuple[Path, Path],
) -> None:
    main, other = checkouts
    _push(other, "app.py")
    _git(main, "branch", "feature")
    feature_before = _git(main, "rev-parse", "feature")

    def switch_while_checking() -> list[Process]:
        _git(main, "switch", "-q", "feature")
        return []

    _, outcome = refresh(main, processes=switch_while_checking)

    assert outcome == Outcome.OTHER_BRANCH
    assert _git(main, "rev-parse", "feature") == feature_before


# Each process is (pid, parent pid, command line, works in the main checkout).
SESSION = (20, 1, "-zsh", True)
AGENT = (21, 20, "claude", True)


@pytest.mark.parametrize(
    "table, expected",
    [
        ([SESSION, AGENT, (22, 21, "node /opt/mcp/server.js", True)], False),
        ([SESSION, AGENT, (22, 21, "/repo/tools/phrocs/dist/phrocs mcp", True)], False),
        ([SESSION, AGENT, (22, 21, "python -m pytest posthog/test", True)], False),
        ([SESSION, (22, 20, "bash bin/download-mmdb", True)], False),
        ([SESSION, AGENT, (22, 21, "/repo/tools/phrocs/dist/phrocs", True)], True),
        ([SESSION, AGENT, (22, 21, "/repo/tools/phrocs/dist/phrocs --config mcp", True)], True),
        (
            [
                SESSION,
                AGENT,
                (22, 21, "phrocs --config bin/phrocs.yaml", False),
                (23, 22, "node frontend/node_modules/.bin/vite", True),
            ],
            True,
        ),
        ([SESSION, (22, 20, "granian --interface asgi posthog.asgi:application", True)], True),
        ([SESSION, AGENT, (22, 21, "python manage.py runserver", True)], True),
    ],
    ids=[
        "mcp_server_of_an_agent",
        "phrocs_mcp_server_of_an_agent",
        "test_run_by_an_agent",
        "script_in_a_shell",
        "dev_stack_started_by_an_agent",
        "phrocs_with_a_config_named_mcp",
        "dev_stack_worker_of_an_agent",
        "web_server_started_by_hand",
        "runserver_started_by_an_agent",
    ],
)
def test_only_the_dev_stack_and_the_devbox_sync_hold_the_checkout(
    checkouts: tuple[Path, Path], tmp_path: Path, table: list[tuple[int, int, str, bool]], expected: bool
) -> None:
    main, _ = checkouts
    elsewhere = tmp_path / "elsewhere"
    processes = [
        Process(pid=pid, parent_pid=parent, command=command, cwd=main if inside else elsewhere)
        for pid, parent, command, inside in table
    ]

    assert is_in_use(main, processes) is expected


@pytest.mark.parametrize(
    "daemon_running, sessions, expected",
    [
        (True, [{"alpha": {"path": "MAIN"}, "paused": False}], True),
        (True, [{"alpha": {"path": "MAIN"}, "paused": True}], False),
        (True, [{"alpha": {"path": "MAIN/.claude/worktrees/agent"}, "paused": False}], False),
        (True, None, True),
        (False, [{"alpha": {"path": "MAIN"}, "paused": False}], False),
    ],
    ids=["mirrors_the_main_checkout", "paused_mirror", "mirrors_a_worktree", "sessions_unknown", "no_daemon_running"],
)
def test_a_devbox_sync_of_the_main_checkout_holds_it_wherever_its_daemon_runs(
    checkouts: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    daemon_running: bool,
    sessions: list[dict[str, Any]] | None,
    expected: bool,
) -> None:
    main, _ = checkouts
    for session in sessions or []:
        session["alpha"]["path"] = session["alpha"]["path"].replace("MAIN", str(main))
    asked: list[bool] = []

    def sync_sessions() -> list[dict[str, Any]] | None:
        asked.append(True)
        return sessions

    monkeypatch.setattr(main_checkout.mutagen, "daemon_running", lambda: daemon_running)
    monkeypatch.setattr(main_checkout.mutagen, "sync_sessions", sync_sessions)

    assert is_in_use(main, []) is expected
    assert bool(asked) is daemon_running
