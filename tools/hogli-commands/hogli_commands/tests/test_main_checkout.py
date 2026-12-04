from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from hogli_commands.main_checkout import Outcome, refresh, track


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


def _nobody() -> set[Path]:
    return set()


def test_daily_checkout_metrics_include_git_health(
    checkouts: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    main, _ = checkouts
    state, outcome = refresh(main, cwds=_nobody)
    pack_dir = main / ".git" / "objects" / "pack"
    (pack_dir / "pack-example.pack").touch()
    (pack_dir / "pack-example.idx").touch()
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr("hogli_commands.main_checkout.telemetry.is_active", lambda: True)
    monkeypatch.setattr(
        "hogli_commands.main_checkout.telemetry.track", lambda name, props: events.append((name, props))
    )
    monkeypatch.setattr("hogli_commands.main_checkout.telemetry.flush", lambda **_: None)

    track(state, outcome, main)

    name, properties = events[0]
    assert name == "main_checkout_checked"
    assert properties["git_pack_count"] == len(list(pack_dir.glob("*.pack")))
    assert properties["git_pack_count_capped"] is False
    assert properties["git_version"] == _git(main, "--version").split()[2]
    assert properties["git_partial_clone"] is False
    assert properties["git_status_succeeded"] is True
    assert properties["git_status_duration_ms"] == state.git_status_duration_ms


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

    _, outcome = refresh(main, cwds=_nobody)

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

    _, outcome = refresh(main, cwds=_nobody)

    assert outcome == Outcome.LOCAL_FILES_IN_THE_WAY
    assert (main / ignored).read_text() == "SECRET=local"


def test_refresh_stops_before_a_lockfile_change_and_waits_there(checkouts: tuple[Path, Path]) -> None:
    main, other = checkouts
    before_lockfile, _, _ = _push(other, "app.py", "uv.lock", "later.py")

    state, first = refresh(main, cwds=_nobody)
    _, second = refresh(main, cwds=_nobody)

    assert state.behind_commits == 3
    assert (first, second) == (Outcome.REFRESHED_UNTIL_LOCKFILE_CHANGE, Outcome.BLOCKED_BY_LOCKFILE_CHANGE)
    assert _git(main, "rev-parse", "HEAD") == before_lockfile


def test_refresh_runs_no_hook_from_the_fetched_commits(checkouts: tuple[Path, Path], tmp_path: Path) -> None:
    main, other = checkouts
    marker = tmp_path / "hook-ran"
    _git(main, "config", "core.hooksPath", ".husky")
    _commit(other, ".husky/post-merge", f"#!/bin/sh\ntouch {marker}\n", executable=True)
    _git(other, "push", "-q", "origin", "master")

    _, outcome = refresh(main, cwds=_nobody)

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

    _, busy = refresh(main, cwds=lambda: {main / "frontend"})
    _, free = refresh(main, cwds=lambda: {nested / "frontend"})

    assert (busy, free) == (Outcome.IN_USE, Outcome.REFRESHED)
