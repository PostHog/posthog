from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from hogli_commands.product.isolation_check import ProductsAt, check_isolation, isolation_issues, parse_git_entries
from hogli_commands.product.paths import is_backend_product_dir

A_BACKEND = "products/a/backend/models.py"
A_FRONTEND = "products/a/frontend/A.tsx"
B_BACKEND = "products/b/backend/__init__.py"


def flagged(issues: list[str]) -> list[str]:
    return [issue.split(" ", 1)[0] for issue in issues]


def commit_tree(git: Callable[..., str], repo: Path, files: list[str], passing: list[str]) -> None:
    for path in files:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("")
    (repo / "hoglint.ledger").write_text("".join(f"level:isolated\t{name}\t-\n" for name in passing))
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "tree")


class TestIsolationCheck:
    @pytest.mark.parametrize(
        "base_paths,base_passing,head_paths,head_passing,expected",
        [
            pytest.param([A_BACKEND], {"a"}, [A_BACKEND, B_BACKEND], {"a"}, ["b"], id="new_failing_product"),
            pytest.param([A_BACKEND], {"a"}, [A_BACKEND, B_BACKEND], {"a", "b"}, [], id="new_passing_product"),
            pytest.param([A_BACKEND], {"a"}, [A_BACKEND], set(), ["a"], id="regressed_product"),
            pytest.param([A_BACKEND], {"a"}, [A_FRONTEND, B_BACKEND], {"a"}, ["b", "a"], id="split_backend_moves"),
            pytest.param([A_BACKEND], {"a"}, [B_BACKEND], {"a"}, ["b"], id="rename_to_failing_product"),
            pytest.param([A_BACKEND], set(), [A_BACKEND], {"a"}, [], id="improving_product_needs_no_edit"),
            pytest.param([A_BACKEND], set(), [A_BACKEND], set(), [], id="old_debt_passes"),
            pytest.param([A_BACKEND, A_FRONTEND], set(), [], set(), [], id="product_removed_entirely"),
            pytest.param([A_BACKEND, A_FRONTEND], set(), [A_FRONTEND], set(), ["a"], id="backend_deleted_product_kept"),
        ],
    )
    def test_failing_products_only_shrink(
        self,
        base_paths: list[str],
        base_passing: set[str],
        head_paths: list[str],
        head_passing: set[str],
        expected: list[str],
    ) -> None:
        base = ProductsAt.from_paths(base_paths, frozenset(base_passing))
        head = ProductsAt.from_paths(head_paths, frozenset(head_passing))
        assert flagged(isolation_issues(base, head)) == expected

    @pytest.mark.parametrize(
        "path,expected",
        [
            pytest.param("products/a/backend/__init__.py", {"a"}, id="init_only_backend"),
            pytest.param("products/a/backend/presentation/views.py", {"a"}, id="nested_module"),
            pytest.param("products/mobile/scripts/make_variant_icons.py", set(), id="python_outside_backend"),
            pytest.param("products/a/backend/README.md", set(), id="backend_without_python"),
            pytest.param("products/_shared/backend/x.py", set(), id="underscore_dir_is_no_product"),
        ],
    )
    def test_backend_inventory(self, path: str, expected: set[str]) -> None:
        assert ProductsAt.from_paths([path], frozenset()).backends == expected

    def test_submodule_backend_counts(self) -> None:
        entries = "100644 x 0\tproducts/a/backend/models.py\x00160000 y 0\tproducts/b/backend\x00"
        paths, links = parse_git_entries(entries)
        assert ProductsAt.from_paths(paths, frozenset(), links).backends == {"a", "b"}

    def test_reads_base_from_git_and_head_from_index(self, tmp_path: Path, git: Callable[..., str]) -> None:
        git(tmp_path, "init", "-q")
        commit_tree(git, tmp_path, [A_BACKEND], passing=["a"])
        base = git(tmp_path, "rev-parse", "HEAD")
        (tmp_path / B_BACKEND).parent.mkdir(parents=True)
        (tmp_path / B_BACKEND).write_text("")
        git(tmp_path, "add", B_BACKEND)

        result = check_isolation(base, repo_root=tmp_path)

        assert flagged(result.issues) == ["b"]

    @pytest.mark.parametrize(
        "head_files,head_links,expected",
        [
            # Git quotes non-ASCII paths in its default output; the check must read them raw.
            pytest.param(["products/café/backend/models.py"], {}, ["café"], id="non_ascii_product_name"),
            # A symlinked backend directory is one tracked entry, with no .py path under it.
            pytest.param(["products/b/impl/models.py"], {"products/b/backend": "impl"}, ["b"], id="symlinked_backend"),
            # A name-based exemption would let a link with that name hide a backend.
            pytest.param(
                ["products/b/impl/models.py"],
                {"products/b/backend/CLAUDE.md": "../impl"},
                ["b"],
                id="link_named_claude_md_counts",
            ),
            pytest.param(
                ["products/b/impl/models.py"],
                {"products/b/backend/code.md": "../impl"},
                ["b"],
                id="other_md_link_counts",
            ),
            # Git lists only the link itself, and discovery follows it to the backend behind it.
            pytest.param(
                ["implementation/backend/models.py"],
                {"products/example": "../implementation"},
                ["example"],
                id="symlinked_product_root",
            ),
        ],
    )
    def test_reads_raw_paths_and_symlinked_backends(
        self,
        head_files: list[str],
        head_links: dict[str, str],
        expected: list[str],
        tmp_path: Path,
        git: Callable[..., str],
    ) -> None:
        git(tmp_path, "init", "-q")
        commit_tree(git, tmp_path, [A_BACKEND], passing=["a"])
        base = git(tmp_path, "rev-parse", "HEAD")
        for path in head_files:
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_text("")
        for link, target in head_links.items():
            (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / link).symlink_to(target)
        git(tmp_path, "add", ".")

        result = check_isolation(base, repo_root=tmp_path)

        assert flagged(result.issues) == expected

    @pytest.mark.parametrize(
        "base",
        [
            pytest.param("does-not-exist", id="unresolvable_base"),
            pytest.param("HEAD~1", id="base_without_ledger"),
        ],
    )
    def test_unreadable_base_fails(self, base: str, tmp_path: Path, git: Callable[..., str]) -> None:
        git(tmp_path, "init", "-q")
        (tmp_path / "README.md").write_text("")
        git(tmp_path, "add", "README.md")
        git(tmp_path, "commit", "-q", "-m", "before the ledger")
        commit_tree(git, tmp_path, [A_BACKEND], passing=["a"])

        result = check_isolation(base, repo_root=tmp_path)

        assert len(result.issues) == 1
        assert "cannot read its input" in result.issues[0]

    def test_missing_origin_master_skips_with_hint(self, tmp_path: Path, git: Callable[..., str]) -> None:
        git(tmp_path, "init", "-q")
        commit_tree(git, tmp_path, [A_BACKEND], passing=[])

        result = check_isolation(None, repo_root=tmp_path)

        assert result.issues == []
        assert len(result.hints) == 1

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
