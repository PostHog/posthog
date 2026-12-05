from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from hogli_commands.depot_mirrors import mirror_names, mirror_violations, record_deltas

TREE = {
    ".depot/workflows/ci-backend.yml": "steps:\n  - uses: ./.depot/actions/setup-uv\n  - uses: './.github/actions/pnpm-install'\n",
    ".github/actions/setup-uv/action.yml": "name: uv\n",
    ".depot/actions/setup-uv/action.yml": "name: uv\n",
    ".github/actions/pnpm-install/action.yml": "name: pnpm\nsteps:\n  - uses: actions/cache/restore@v1\n  - install\n",
    ".depot/actions/pnpm-install/action.yml": (
        "name: pnpm\nsteps:\n  - uses: actions/cache/restore@v1\n  - install\n  - uses: actions/cache/save@v1 # v1.0.0\n"
        "  - uses: depot/setup-action@v3\n"
    ),
    ".github/actions/semgrep-ci/action.yml": "name: not used by depot\n",
    ".github/actions/twin-steps/action.yml": "- name: verify\n  echo ready\n  echo done\n- name: log\n  echo ready\n  echo done\n",
    ".depot/actions/twin-steps/action.yml": (
        "- name: verify\n  echo ready\n  check-signature\n  echo done\n- name: log\n  echo ready\n  echo done\n"
    ),
}


def _prepend(root: Path, line: str, *relatives: str) -> None:
    for relative in relatives:
        path = root / relative
        path.write_text(line + path.read_text())


def _replace(root: Path, old: str, new: str, *relatives: str) -> None:
    for relative in relatives:
        path = root / relative
        path.write_text(path.read_text().replace(old, new))


def _drift_mirror_used_through_parent_dir(root: Path) -> None:
    (root / ".depot/workflows/ci-backend.yml").write_text("steps:\n  - uses: ./.github/actions/../actions/setup-uv\n")
    _prepend(root, "# drift\n", ".depot/actions/setup-uv/action.yml")


class TestMirrorViolations:
    @pytest.mark.parametrize(
        "mutate,expected",
        [
            pytest.param(lambda root: None, None, id="in-sync-with-delta-mirror"),
            pytest.param(
                lambda root: _prepend(root, "# edit\n", ".github/actions/semgrep-ci/action.yml"),
                None,
                id="action-depot-does-not-use",
            ),
            pytest.param(
                lambda root: (root / ".github/actions/setup-uv/node_modules.bin").write_bytes(b"\xff\x00"),
                None,
                id="untracked-file-ignored",
            ),
            pytest.param(
                lambda root: _prepend(
                    root,
                    "# ported\n",
                    ".github/actions/pnpm-install/action.yml",
                    ".depot/actions/pnpm-install/action.yml",
                ),
                None,
                id="change-ported-to-both-copies-of-delta-mirror",
            ),
            pytest.param(
                lambda root: _replace(
                    root,
                    "@v1",
                    "@v2",
                    ".github/actions/pnpm-install/action.yml",
                    ".depot/actions/pnpm-install/action.yml",
                ),
                None,
                id="pin-in-delta-line-bumped-in-both-copies",
            ),
            pytest.param(
                lambda root: _replace(root, "save@v1", "save@v2", ".depot/actions/pnpm-install/action.yml"),
                "actions/cache has more than one pin across .github/actions/pnpm-install/ and .depot/actions/pnpm-install/",
                id="pin-bumped-in-one-copy",
            ),
            pytest.param(
                lambda root: _replace(
                    root, "actions/cache/save@v1", "Actions/cache/save@v2", ".depot/actions/pnpm-install/action.yml"
                ),
                "actions/cache has more than one pin across",
                id="pin-bumped-in-one-copy-with-other-case",
            ),
            pytest.param(
                lambda root: _replace(
                    root, "setup-action@v3", "setup-action@v4", ".depot/actions/pnpm-install/action.yml"
                ),
                ".depot/actions/pnpm-install/ differs from .github/actions/pnpm-install/ by more than",
                id="pin-only-in-mirror-changes",
            ),
            pytest.param(
                lambda root: _prepend(root, "# edit\n", ".github/actions/setup-uv/action.yml"),
                ".depot/actions/setup-uv/ differs from .github/actions/setup-uv/ and has no recorded delta",
                id="exact-mirror-drifts",
            ),
            pytest.param(
                _drift_mirror_used_through_parent_dir,
                ".depot/actions/setup-uv/ differs from .github/actions/setup-uv/ and has no recorded delta",
                id="mirror-used-through-unmatched-path-drifts",
            ),
            pytest.param(
                lambda root: (root / ".depot/actions/setup-uv/action.yml").write_text("name: uv\f"),
                ".depot/actions/setup-uv/ differs from .github/actions/setup-uv/ and has no recorded delta",
                id="mirror-differs-only-by-line-break",
            ),
            pytest.param(
                lambda root: _prepend(root, "# edit\n", ".github/actions/pnpm-install/action.yml"),
                ".depot/actions/pnpm-install/ differs from .github/actions/pnpm-install/ by more than",
                id="delta-mirror-drifts",
            ),
            pytest.param(
                lambda root: (root / ".depot/actions/pnpm-install/action.yml").write_text(
                    "name: pnpm\nsteps:\n  - uses: actions/cache/restore@v1\n  - uses: actions/cache/save@v1 # v1.0.0\n  - install\n"
                ),
                ".depot/actions/pnpm-install/ differs from .github/actions/pnpm-install/ by more than",
                id="delta-line-moves",
            ),
            pytest.param(
                lambda root: (root / ".depot/actions/twin-steps/action.yml").write_text(
                    "- name: verify\n  echo ready\n  echo done\n- name: log\n  echo ready\n  check-signature\n  echo done\n"
                ),
                ".depot/actions/twin-steps/ differs from .github/actions/twin-steps/ by more than",
                id="delta-line-moves-between-identical-steps",
            ),
            pytest.param(
                lambda root: shutil.rmtree(root / ".depot/actions/pnpm-install"),
                "but .depot/actions/pnpm-install/ does not exist",
                id="used-mirror-deleted",
            ),
            pytest.param(
                lambda root: (root / ".depot/mirror-deltas/semgrep-ci.diff").write_text("@@\n"),
                ".depot/mirror-deltas/semgrep-ci.diff records a delta for an action with no Depot mirror",
                id="stale-delta-left-behind",
            ),
        ],
    )
    def test_reports_drift(
        self,
        tmp_path: Path,
        git: Callable[..., str],
        mutate: Callable[[Path], object],
        expected: str | None,
    ) -> None:
        for relative, content in TREE.items():
            (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / relative).write_text(content)
        git(tmp_path, "init", "-q")
        git(tmp_path, "add", "-A")
        record_deltas(tmp_path, mirror_names(tmp_path))
        mutate(tmp_path)

        violations = mirror_violations(tmp_path)

        if expected is None:
            assert violations == []
        else:
            assert any(expected in violation for violation in violations), violations
