from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from hogli_commands.main_checkout import Outcome, refresh


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content)
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--no-verify", "-m", name)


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


def _no_install(root: Path) -> bool:
    raise AssertionError("dependencies must not be installed")


def _on_feature_branch(main: Path) -> None:
    _git(main, "switch", "-q", "-c", "feature")


def _with_local_change(main: Path) -> None:
    (main / "uv.lock").write_text("edited")


def _with_unpushed_commit(main: Path) -> None:
    _commit(main, "notes.txt", "local")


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
    _commit(other, "app.py", "new")
    _git(other, "push", "-q", "origin", "master")
    setup(main)
    head_before = _git(main, "rev-parse", "HEAD")

    _, outcome = refresh(main, cwds=set(), install=_no_install)

    assert outcome == expected
    assert _git(main, "rev-parse", "HEAD") == head_before


@pytest.mark.parametrize(
    "changed_file, install_works, expected, moves",
    [
        ("app.py", True, Outcome.REFRESHED, True),
        ("uv.lock", True, Outcome.REFRESHED_WITH_INSTALL, True),
        ("uv.lock", False, Outcome.INSTALL_FAILED, False),
    ],
    ids=["code_only", "lockfile_changed", "install_failed"],
)
def test_refresh_fast_forwards_and_installs_only_when_a_lockfile_changed(
    checkouts: tuple[Path, Path], changed_file: str, install_works: bool, expected: Outcome, moves: bool
) -> None:
    main, other = checkouts
    _commit(other, changed_file, "v2")
    _git(other, "push", "-q", "origin", "master")
    head_before = _git(main, "rev-parse", "HEAD")
    installs: list[Path] = []

    state, outcome = refresh(main, cwds=set(), install=lambda root: installs.append(root) or install_works)

    assert outcome == expected
    assert state.behind_commits == 1
    assert _git(main, "rev-parse", "HEAD") == (_git(other, "rev-parse", "HEAD") if moves else head_before)
    assert installs == ([] if changed_file == "app.py" else [main])


def test_refresh_waits_for_a_process_in_the_checkout_but_not_for_one_in_a_nested_worktree(
    checkouts: tuple[Path, Path],
) -> None:
    main, other = checkouts
    _commit(other, "app.py", "new")
    _git(other, "push", "-q", "origin", "master")
    nested = main / ".claude" / "worktrees" / "agent"
    _git(main, "worktree", "add", "-q", "--detach", str(nested))

    _, busy = refresh(main, cwds={main / "frontend"}, install=_no_install)
    _, free = refresh(main, cwds={nested / "frontend"}, install=_no_install)

    assert (busy, free) == (Outcome.IN_USE, Outcome.REFRESHED)
