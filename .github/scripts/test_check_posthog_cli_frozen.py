import sys
import subprocess
import importlib.util
from collections.abc import Callable
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).with_name("check-posthog-cli-frozen.py")
SPEC = importlib.util.spec_from_file_location("check_posthog_cli_frozen", SCRIPT_PATH)
assert SPEC is not None
assert SPEC.loader is not None
check_posthog_cli_frozen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_posthog_cli_frozen)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = tmp_path / "repo"
    (repo / "cli" / "src").mkdir(parents=True)
    (repo / "cli" / "src" / "main.rs").write_text("fn main() {}\n")
    (repo / "hog").mkdir()
    (repo / "hog" / "index.ts").write_text("export {}\n")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    monkeypatch.chdir(repo)
    return repo


def _main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["check-posthog-cli-frozen.py", "--against", "master", *args])
    return check_posthog_cli_frozen.main()


def _edit(repo: Path) -> str:
    (repo / "cli" / "src" / "main.rs").write_text("fn main() { println!(); }\n")
    return "cli/src/main.rs"


def _add(repo: Path) -> str:
    (repo / "cli" / "src" / "new.rs").touch()
    return "cli/src/new.rs"


def _move_out(repo: Path) -> str:
    _git(repo, "mv", "cli/src/main.rs", "hog/main.rs")
    return "cli/src/main.rs"


@pytest.mark.parametrize("change", [_edit, _add, _move_out], ids=["edit", "new_empty_file", "move_out_of_cli"])
def test_committed_change_under_cli_is_flagged(
    change: Callable[[Path], str], repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = change(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change posthog-cli")

    assert _main(monkeypatch, "--committed") == 1
    assert path in capsys.readouterr().out


def test_untracked_file_under_cli_is_flagged(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _add(repo)

    assert _main(monkeypatch) == 1
    assert path in capsys.readouterr().out


def test_change_outside_cli_passes(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "hog" / "index.ts").write_text("export const x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change hog")

    assert _main(monkeypatch, "--committed") == 0
