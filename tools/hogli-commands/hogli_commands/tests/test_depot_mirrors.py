from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from hogli_commands.depot_mirrors import mirror_violations, record_deltas

TREE = {
    ".depot/workflows/ci-backend.yml": "steps:\n  - uses: ./.depot/actions/setup-uv\n  - uses: './.github/actions/pnpm-install'\n",
    ".github/actions/setup-uv/action.yml": "name: uv\n",
    ".depot/actions/setup-uv/action.yml": "name: uv\n",
    ".github/actions/pnpm-install/action.yml": "name: pnpm\nsteps:\n  - restore\n  - install\n",
    ".depot/actions/pnpm-install/action.yml": "name: pnpm\nsteps:\n  - restore\n  - install\n  - save\n",
    ".github/actions/semgrep-ci/action.yml": "name: not used by depot\n",
}


def _prepend(root: Path, relative: str, line: str) -> None:
    path = root / relative
    path.write_text(line + path.read_text())


class TestMirrorViolations:
    @pytest.mark.parametrize(
        "mutate,expected",
        [
            pytest.param(lambda root: None, None, id="in-sync-with-delta-mirror"),
            pytest.param(
                lambda root: _prepend(root, ".github/actions/semgrep-ci/action.yml", "# edit\n"),
                None,
                id="action-depot-does-not-use",
            ),
            pytest.param(
                lambda root: [
                    _prepend(root, f"{tree}/actions/pnpm-install/action.yml", "# ported\n")
                    for tree in (".github", ".depot")
                ],
                None,
                id="change-ported-to-both-copies-of-delta-mirror",
            ),
            pytest.param(
                lambda root: _prepend(root, ".github/actions/setup-uv/action.yml", "# edit\n"),
                ".depot/actions/setup-uv/ differs from .github/actions/setup-uv/ and has no recorded delta",
                id="exact-mirror-drifts",
            ),
            pytest.param(
                lambda root: _prepend(root, ".github/actions/pnpm-install/action.yml", "# edit\n"),
                ".depot/actions/pnpm-install/ differs from .github/actions/pnpm-install/ by more than",
                id="delta-mirror-drifts",
            ),
            pytest.param(
                lambda root: shutil.rmtree(root / ".depot/actions/pnpm-install"),
                "but .depot/actions/pnpm-install/ does not exist",
                id="used-mirror-deleted",
            ),
        ],
    )
    def test_reports_drift(self, tmp_path: Path, mutate: Callable[[Path], object], expected: str | None) -> None:
        for relative, content in TREE.items():
            (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / relative).write_text(content)
        record_deltas(tmp_path)
        mutate(tmp_path)

        violations = mirror_violations(tmp_path)

        if expected is None:
            assert violations == []
        else:
            assert any(expected in violation for violation in violations), violations
