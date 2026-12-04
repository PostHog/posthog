from __future__ import annotations

from pathlib import Path

import pytest

from hogli_commands.product import gh as gh_module
from hogli_commands.product.checks import (
    BackendPackageMarkerCheck,
    CheckContext,
    ContractCheckTaskCheck,
    FileFolderConflictsCheck,
    OrphanedTestFilesCheck,
    ProductYamlCheck,
    ProductYamlOwnersCheck,
    SystemChecksCheck,
)
from hogli_commands.product.paths import PRODUCTS_DIR

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_product(tmp_path: Path, *, strict: bool = False) -> CheckContext:
    product_dir = tmp_path / "my_product"
    backend_dir = product_dir / "backend"
    backend_dir.mkdir(parents=True)

    if strict:
        (backend_dir / "facade").mkdir(parents=True, exist_ok=True)
        (backend_dir / "facade" / "contracts.py").write_text("")
        (backend_dir / "facade" / "api.py").write_text("def get_thing():\n    pass\n")

    return CheckContext(
        name="my_product",
        product_dir=product_dir,
        backend_dir=backend_dir,
        has_facade_contracts=strict,
        structure={},
    )


# ---------------------------------------------------------------------------
# ContractCheckTaskCheck
# ---------------------------------------------------------------------------


class TestContractCheckTaskCheck:
    @pytest.mark.parametrize(
        "files,leftover",
        [
            ({"package.json": '{"scripts": {"backend:contract-check": "true"}}'}, "package.json"),
            ({"turbo.json": '{"tasks": {"backend:contract-check": {"inputs": []}}}'}, "turbo.json"),
            ({"package.json": '{"scripts": {"build": "tsc"}}', "turbo.json": '{"tasks": {}}'}, None),
        ],
    )
    def test_names_a_leftover_task(self, tmp_path: Path, files: dict[str, str], leftover: str | None) -> None:
        product_dir = tmp_path / "test_product"
        product_dir.mkdir()
        for name, text in files.items():
            (product_dir / name).write_text(text)
        ctx = CheckContext(
            name="test_product",
            product_dir=product_dir,
            backend_dir=product_dir / "backend",
            has_facade_contracts=False,
            structure={},
        )
        issues = ContractCheckTaskCheck().run(ctx).issues
        assert [issue.split(" ", 1)[0] for issue in issues] == ([leftover] if leftover else [])


# ---------------------------------------------------------------------------
# ProductYamlCheck
# ---------------------------------------------------------------------------

yaml_check = ProductYamlCheck()
owners_check = ProductYamlOwnersCheck()


def _make_yaml_ctx(tmp_path: Path, yaml_content: str | None = None) -> CheckContext:
    product_dir = tmp_path / "test_product"
    product_dir.mkdir()
    backend_dir = product_dir / "backend"
    backend_dir.mkdir()
    if yaml_content is not None:
        (product_dir / "product.yaml").write_text(yaml_content)
    return CheckContext(
        name="test_product",
        product_dir=product_dir,
        backend_dir=backend_dir,
        has_facade_contracts=False,
        structure={},
    )


class TestProductYamlCheck:
    def test_missing_file(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path)
        result = yaml_check.run(ctx)
        assert any("Missing product.yaml" in i for i in result.issues)

    def test_valid_yaml(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners:\n  - team-foo\n")
        result = yaml_check.run(ctx)
        assert not result.issues

    def test_invalid_yaml(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: [\ninvalid")
        result = yaml_check.run(ctx)
        assert any("invalid YAML" in i for i in result.issues)

    def test_non_dict_yaml(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "- just\n- a\n- list\n")
        result = yaml_check.run(ctx)
        assert any("must be a YAML mapping" in i for i in result.issues)

    def test_missing_name(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "owners:\n  - team-foo\n")
        result = yaml_check.run(ctx)
        assert any("missing 'name'" in i for i in result.issues)

    def test_missing_owners(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\n")
        result = yaml_check.run(ctx)
        assert any("missing 'owners'" in i for i in result.issues)

    def test_owners_must_be_list(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners: team-foo\n")
        result = yaml_check.run(ctx)
        assert any("list of strings" in i for i in result.issues)

    def test_owners_must_be_strings(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners:\n  - 123\n")
        result = yaml_check.run(ctx)
        assert any("list of strings" in i for i in result.issues)

    def test_name_must_be_string(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: 42\nowners:\n  - team-foo\n")
        result = yaml_check.run(ctx)
        assert any("missing 'name'" in i for i in result.issues)

    @pytest.mark.parametrize("value,valid", [("true", True), ("false", True), ("'true'", False), ("yes please", False)])
    def test_sensitive_must_be_boolean(self, tmp_path: Path, value: str, valid: bool) -> None:
        ctx = _make_yaml_ctx(tmp_path, f"name: My product\nowners:\n  - team-foo\nsensitive: {value}\n")
        result = yaml_check.run(ctx)
        assert (not result.issues) is valid, result.issues


class TestProductYamlOwnersCheck:
    def test_skip_when_no_owners(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\n")
        result = owners_check.run(ctx)
        assert result.skip

    def test_skip_when_owners_wrong_type(self, tmp_path: Path) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners: team-foo\n")
        result = owners_check.run(ctx)
        assert result.skip

    def test_invalid_slug_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners:\n  - team-nonexistent\n")
        monkeypatch.setattr(gh_module, "get_team_slugs", lambda: ({"team-real"}, ""))
        result = owners_check.run(ctx)
        assert any("team-nonexistent" in i for i in result.issues)

    def test_valid_slug_passes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners:\n  - team-real\n")
        monkeypatch.setattr(gh_module, "get_team_slugs", lambda: ({"team-real"}, ""))
        result = owners_check.run(ctx)
        assert not result.issues

    def test_gh_unavailable_is_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ctx = _make_yaml_ctx(tmp_path, "name: My product\nowners:\n  - team-foo\n")
        monkeypatch.setattr(gh_module, "get_team_slugs", lambda: (None, "gh CLI not found"))
        result = owners_check.run(ctx)
        assert result.issues
        assert any("gh CLI" in i for i in result.issues)


# ---------------------------------------------------------------------------
# FileFolderConflictsCheck — file vs package twin detection
# ---------------------------------------------------------------------------

# Structure mirrors product_structure.yaml: subdirs (logic/, tasks/, facade/)
# are packages regardless of whether they declare an __init__.py in the
# structure; models can be either a file or folder via can_be_folder.
_CONFLICT_STRUCTURE = {
    "backend_files": {
        "models.py": {"can_be_folder": True},
        "logic/": {"__init__.py": {}},
        "tasks/": {"tasks.py": {}},  # no __init__.py declared — namespace package
        "facade/": {"api.py": {}, "contracts.py": {}},
    },
}

conflict_check = FileFolderConflictsCheck()


def _make_backend(tmp_path: Path, files: list[str]) -> CheckContext:
    """Create a product with the given files/dirs under backend/. Trailing '/' = directory."""
    product_dir = tmp_path / "p"
    backend = product_dir / "backend"
    backend.mkdir(parents=True)
    for f in files:
        target = backend / f.rstrip("/")
        if f.endswith("/"):
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("")
    return CheckContext(
        name="p",
        product_dir=product_dir,
        backend_dir=backend,
        has_facade_contracts=False,
        structure=_CONFLICT_STRUCTURE,
    )


class TestFileFolderConflictsCheck:
    def test_skip_when_no_backend(self, tmp_path: Path) -> None:
        product_dir = tmp_path / "p"
        product_dir.mkdir()
        ctx = CheckContext(
            name="p",
            product_dir=product_dir,
            backend_dir=product_dir / "backend",
            has_facade_contracts=False,
            structure=_CONFLICT_STRUCTURE,
        )
        assert conflict_check.run(ctx).skip is True

    @pytest.mark.parametrize(
        "files, expect_conflicts",
        [
            # Pattern A (can_be_folder): models.py only / models/ only — both fine
            (["models.py"], []),
            (["models/"], []),
            (["models.py", "models/"], ["models.py"]),
            # Pattern B (package init): logic.py only / logic/ only — both fine
            (["logic/__init__.py"], []),
            (["logic.py"], []),
            (["logic/"], []),  # half-migrated package without __init__.py
            (["logic.py", "logic/__init__.py"], ["logic.py"]),
            (["logic.py", "logic/"], ["logic.py"]),  # __init__.py absent — still flagged
            # Pattern B also covers other canonical packages — stray tasks.py is a mistake
            (["tasks/__init__.py"], []),
            (["tasks.py", "tasks/__init__.py"], ["tasks.py"]),
            # Namespace-package subdir (no __init__.py declared in structure) — stem still detected
            (["facade/api.py"], []),
            (["facade.py", "facade/api.py"], ["facade.py"]),
            # Multiple conflicts at once
            (["logic.py", "logic/", "models.py", "models/"], ["logic.py", "models.py"]),
        ],
    )
    def test_conflict_detection(self, tmp_path: Path, files: list[str], expect_conflicts: list[str]) -> None:
        ctx = _make_backend(tmp_path, files)
        result = conflict_check.run(ctx)
        if not expect_conflicts:
            assert not result.issues, f"unexpected conflicts: {result.issues}"
            return
        assert len(result.issues) == len(expect_conflicts)
        for stem in expect_conflicts:
            assert any(f"backend/{stem}" in i and f"backend/{stem[:-3]}/" in i for i in result.issues), result.issues


# ---------------------------------------------------------------------------
# OrphanedTestFilesCheck
# ---------------------------------------------------------------------------


class TestOrphanedTestFilesCheck:
    _orphan_check = OrphanedTestFilesCheck()

    def _ctx(self, tmp_path: Path, name: str, conftest: str | None = None) -> CheckContext:
        products_dir = tmp_path / "products"
        product_dir = products_dir / name
        (product_dir / "backend").mkdir(parents=True)
        # The real conftest, so the cases below also break when its exclusion list changes shape.
        conftest_text = (PRODUCTS_DIR / "conftest.py").read_text() if conftest is None else conftest
        (products_dir / "conftest.py").write_text(conftest_text)
        return CheckContext(
            name=name,
            product_dir=product_dir,
            backend_dir=product_dir / "backend",
            has_facade_contracts=False,
            structure={},
        )

    def test_skip_when_no_test_files(self, tmp_path: Path) -> None:
        ctx = self._ctx(tmp_path, "my_product")
        assert self._orphan_check.run(ctx).skip is True

    @pytest.mark.parametrize(
        "product,test_file,orphan",
        [
            ("my_product", "backend/api/test/test_thing.py", False),
            ("my_product", "scripts/test_script.py", False),
            ("tasks", "backend/temporal/tests/test_workflow.py", False),
            # A deeper dags/ is product code that the product run collects.
            ("my_product", "backend/dags/test_asset.py", False),
            ("my_product", "dags/tests/test_asset.py", False),
            ("signals", "backend/emission/test_emit.py", False),
            ("stamphog", "packages/pr-approval-agent/test_gates.py", False),
            ("warehouse_sources", "sources/stripe/tests/test_source.py", False),
            ("signals", "eval/test_eval.py", True),
            ("stamphog", "packages/other-package/test_thing.py", True),
            ("my_product", "eval/test_eval.py", False),
        ],
    )
    def test_flags_only_test_files_no_runner_collects(
        self, tmp_path: Path, product: str, test_file: str, orphan: bool
    ) -> None:
        ctx = self._ctx(tmp_path, product)
        path = ctx.product_dir / test_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        issues = self._orphan_check.run(ctx).issues
        assert [test_file in issue for issue in issues] == ([True] if orphan else [])

    def test_fails_when_conftest_has_no_exclusion_list(self, tmp_path: Path) -> None:
        ctx = self._ctx(tmp_path, "signals", conftest="import pytest\n")
        (ctx.product_dir / "eval").mkdir()
        (ctx.product_dir / "eval" / "test_eval.py").write_text("")
        issues = self._orphan_check.run(ctx).issues
        assert len(issues) == 1 and "_SUBTREES_RUN_ELSEWHERE" in issues[0]


class TestBackendPackageMarker:
    check = BackendPackageMarkerCheck()

    def _product(self, tmp_path: Path, *, markers: list[str], trees: list[str]) -> CheckContext:
        ctx = _make_product(tmp_path, strict=True)
        for tree in trees:
            (ctx.backend_dir / tree).mkdir(parents=True, exist_ok=True)
            (ctx.backend_dir / tree / "views.py").write_text("x = 1\n")
        for marker in markers:
            (ctx.backend_dir / marker / "__init__.py").write_text("")
        return ctx

    @pytest.mark.parametrize(
        "markers, expected",
        [
            # every level marked -> each module has its full dotted name
            ([".", "facade", "presentation", "presentation/views"], set()),
            # backend/ alone is not enough: mypy stops at the first unmarked level, so
            # every module below reads under a short name
            ([".", "facade", "presentation"], {"backend/presentation/views/"}),
            ([".", "facade"], {"backend/presentation/", "backend/presentation/views/"}),
            # missing at the root hides the entire backend
            (["facade", "presentation", "presentation/views"], {"backend/"}),
        ],
    )
    def test_missing_markers_on_contract_paths(self, tmp_path: Path, markers: list[str], expected: set[str]) -> None:
        ctx = self._product(tmp_path, markers=markers, trees=["presentation", "presentation/views"])
        assert set(self.check._missing_markers(ctx)) == expected

    def test_directories_outside_the_contract_trees_are_left_alone(self, tmp_path: Path) -> None:
        # test dirs and generated trees are namespace packages on purpose — flagging them would
        # mean thousands of pointless files
        ctx = self._product(tmp_path, markers=[".", "facade"], trees=[])
        (ctx.backend_dir / "temporal" / "sources" / "stripe").mkdir(parents=True)
        (ctx.backend_dir / "temporal" / "sources" / "stripe" / "source.py").write_text("x = 1\n")
        (ctx.backend_dir / "tests").mkdir()
        (ctx.backend_dir / "tests" / "test_thing.py").write_text("x = 1\n")
        assert self.check._missing_markers(ctx) == []

    def test_empty_directories_need_no_marker(self, tmp_path: Path) -> None:
        ctx = self._product(tmp_path, markers=[".", "facade"], trees=[])
        (ctx.backend_dir / "facade" / "empty").mkdir()
        assert self.check._missing_markers(ctx) == []


# ---------------------------------------------------------------------------
# SystemChecksCheck — Django system checks live in backend/checks.py
# ---------------------------------------------------------------------------

_READY_IMPORTS_CHECKS = """
from django.apps import AppConfig


class PConfig(AppConfig):
    name = "products.p.backend"

    def ready(self):
        from products.p.backend import checks  # noqa: F401
"""

_READY_WITHOUT_CHECKS = """
from django.apps import AppConfig


class PConfig(AppConfig):
    name = "products.p.backend"
"""

_CHECKS_MODULE = """
from posthog.checks import register_check

P_CHECK = "{check_id}"


@register_check(P_CHECK)
def check_p(app_configs, **kwargs):
    return []
"""

_DJANGO_REGISTER_ELSEWHERE = """
from django.core import checks


@checks.register()
def check_p(app_configs, **kwargs):
    return []
"""


def _system_checks_ctx(tmp_path: Path, files: dict[str, str]) -> CheckContext:
    product_dir = tmp_path / "p"
    backend = product_dir / "backend"
    backend.mkdir(parents=True)
    for rel, content in files.items():
        (backend / rel).parent.mkdir(parents=True, exist_ok=True)
        (backend / rel).write_text(content)
    return CheckContext(
        name="p",
        product_dir=product_dir,
        backend_dir=backend,
        has_facade_contracts=False,
        structure={},
    )


class TestSystemChecksCheck:
    @pytest.mark.parametrize(
        "files, expected",
        [
            ({"apps.py": _READY_WITHOUT_CHECKS}, []),
            (
                {"apps.py": _READY_IMPORTS_CHECKS, "checks.py": _CHECKS_MODULE.format(check_id="posthog.p.E001")},
                [],
            ),
            (
                {
                    "apps.py": _READY_IMPORTS_CHECKS.replace(
                        "from products.p.backend import checks", "from . import checks"
                    ),
                    "checks.py": _CHECKS_MODULE.format(check_id="posthog.p.W001"),
                },
                [],
            ),
            (
                {"apps.py": _READY_WITHOUT_CHECKS, "logic/settings_guard.py": _DJANGO_REGISTER_ELSEWHERE},
                ["backend/logic/settings_guard.py registers a Django system check"],
            ),
            (
                {"apps.py": _READY_IMPORTS_CHECKS, "checks.py": _CHECKS_MODULE.format(check_id="p.E001")},
                ["check ID 'p.E001'"],
            ),
            (
                {"apps.py": _READY_IMPORTS_CHECKS, "checks.py": _CHECKS_MODULE.format(check_id="posthog.other.E001")},
                ["check ID 'posthog.other.E001'"],
            ),
            (
                {"apps.py": _READY_WITHOUT_CHECKS, "checks.py": _CHECKS_MODULE.format(check_id="posthog.p.E001")},
                ["never imported by apps.py ready()"],
            ),
            (
                {
                    "apps.py": _READY_WITHOUT_CHECKS,
                    "logic/guard.py": "import posthog.checks as checks\n\n\n@checks.register_check('posthog.p.W001')\n"
                    "def check_p(app_configs, **kwargs):\n    return []\n",
                },
                ["backend/logic/guard.py registers a Django system check"],
            ),
            (
                {
                    "apps.py": _READY_IMPORTS_CHECKS.replace(
                        "        from products.p.backend import checks",
                        "        from typing import TYPE_CHECKING\n\n        if TYPE_CHECKING:\n"
                        "            from products.p.backend import checks",
                    ),
                    "checks.py": _CHECKS_MODULE.format(check_id="posthog.p.E001"),
                },
                ["never imported by apps.py ready()"],
            ),
            (
                {
                    "apps.py": _READY_IMPORTS_CHECKS.replace(
                        "        from products.p.backend import checks",
                        "        import typing\n\n        if not typing.TYPE_CHECKING:\n"
                        "            from products.p.backend import checks",
                    ),
                    "checks.py": _CHECKS_MODULE.format(check_id="posthog.p.E001"),
                },
                [],
            ),
        ],
    )
    def test_system_check_placement_ids_and_registration(
        self, tmp_path: Path, files: dict[str, str], expected: list[str]
    ) -> None:
        issues = SystemChecksCheck().run(_system_checks_ctx(tmp_path, files)).issues
        assert len(issues) == len(expected), issues
        for fragment, issue in zip(expected, issues):
            assert fragment in issue
