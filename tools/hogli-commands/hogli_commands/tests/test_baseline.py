from __future__ import annotations

from pathlib import Path

import pytest

from hogli_commands.product.baseline import baseline_issues, regenerated_baseline
from hogli_commands.product.paths import is_backend_product_dir


class TestIsolationBaseline:
    @pytest.mark.parametrize(
        "not_passing,baseline,base_baseline,expected",
        [
            pytest.param({"alerts"}, {"alerts"}, {"alerts"}, 0, id="in_sync"),
            pytest.param({"alerts", "canvas"}, {"alerts"}, {"alerts"}, 1, id="not_passing_missing_from_baseline"),
            pytest.param({"alerts", "canvas"}, {"alerts", "canvas"}, {"alerts"}, 1, id="line_added"),
            pytest.param(
                {"alerts"}, {"alerts", "wizard"}, {"alerts", "wizard"}, 1, id="stale_line_for_passing_product"
            ),
            pytest.param({"alerts"}, {"alerts"}, {"alerts", "wizard"}, 0, id="line_removed"),
            pytest.param({"alerts", "canvas"}, {"alerts", "canvas"}, None, 0, id="no_base_skips_added_check"),
            pytest.param(set(), set(), set(), 0, id="empty_both"),
        ],
    )
    def test_baseline_only_shrinks(
        self, not_passing: set[str], baseline: set[str], base_baseline: set[str] | None, expected: int
    ) -> None:
        assert len(baseline_issues(not_passing, baseline, base_baseline)) == expected

    def test_regenerate_removes_lines_and_never_adds_one(self) -> None:
        assert regenerated_baseline(not_passing={"alerts", "canvas"}, baseline={"alerts", "wizard"}) == {"alerts"}

    @pytest.mark.parametrize(
        "with_python,expected",
        [
            pytest.param(True, True, id="with_python"),
            pytest.param(False, False, id="empty_leftover_dir"),
        ],
    )
    def test_discovery_requires_python(self, with_python: bool, expected: bool, tmp_path: Path) -> None:
        backend = tmp_path / "some_product" / "backend"
        backend.mkdir(parents=True)
        if with_python:
            (backend / "models.py").write_text("")
        assert is_backend_product_dir(tmp_path / "some_product") is expected

    def test_discovery_skips_products_without_a_backend(self, tmp_path: Path) -> None:
        product = tmp_path / "frontend_only"
        product.mkdir()
        assert is_backend_product_dir(product) is False
