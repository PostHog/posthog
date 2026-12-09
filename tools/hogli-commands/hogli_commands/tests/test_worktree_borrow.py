from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[4] / "bin" / "helpers" / "worktree-borrow.sh"
LOCK = "lock v2\n"
BORROW_VARIABLES = ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_NO_SYNC", "POSTHOG_BORROW_NODE")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def clones(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "master")
    for lockfile in ("pnpm-lock.yaml", "uv.lock"):
        (main / lockfile).write_text(LOCK)
    _git(main, "add", ".")
    _git(main, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--no-verify", "-m", "init")
    (main / "node_modules" / ".pnpm").mkdir(parents=True)
    (main / ".flox" / "cache" / "venv").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    _git(main, "worktree", "add", "-q", "--detach", str(worktree))
    return main, worktree


def _borrow(worktree: Path) -> str:
    script = (
        f'. "{HELPER}"; posthog_worktree_borrow all; echo "node=${{POSTHOG_BORROW_NODE:-0}} venv=${{VIRTUAL_ENV:+1}}"'
    )
    env = {key: value for key, value in os.environ.items() if key not in BORROW_VARIABLES}
    result = subprocess.run(["sh", "-c", script], cwd=worktree, env=env, check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.mark.parametrize(
    "receipts, expected",
    [
        ({}, "node=1 venv=1"),
        (
            {
                ".flox/cache/installed-pnpm-lock.yaml": LOCK,
                ".flox/cache/installed-uv.lock": LOCK,
                "node_modules/.pnpm/lock.yaml": LOCK,
            },
            "node=1 venv=1",
        ),
        (
            {".flox/cache/installed-pnpm-lock.yaml": "pending\n", ".flox/cache/installed-uv.lock": "pending\n"},
            "node=0 venv=",
        ),
        ({"node_modules/.pnpm/lock.yaml": "lock v3\n"}, "node=0 venv=1"),
    ],
    ids=["never_stamped", "install_finished", "install_pending", "node_installed_by_hand_from_another_lockfile"],
)
def test_borrow_lends_only_what_the_main_clone_finished_installing(
    clones: tuple[Path, Path], receipts: dict[str, str], expected: str
) -> None:
    main, worktree = clones
    for relative, content in receipts.items():
        (main / relative).write_text(content)

    assert _borrow(worktree) == expected
