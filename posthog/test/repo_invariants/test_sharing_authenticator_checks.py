"""A check for a share link's authenticator admits both of them.

A share link authenticates through `SharingAccessTokenAuthentication` when it has no password and
through `SharingPasswordProtectedAuthentication` when it has one. Code that picks a share-only
serializer, queryset or limit by testing only the first class gives a password-protected share the
response meant for a project member.

To clear a violation, call `is_sharing_request(request)` from `posthog.auth`, or test both classes.
Add the scope to `SINGLE_CLASS_CHECKS` instead only when the check must tell the two apart, with the reason.

    pytest posthog/test/repo_invariants/test_sharing_authenticator_checks.py
"""

import ast
from pathlib import Path

from repo_invariant_scan_scope import ScanScope

REPO_ROOT = Path(__file__).resolve().parents[3]
SCANNED_ROOTS = ("common", "ee", "posthog", "products")
SKIPPED_PARTS = {"test", "tests", "migrations"}

TOKEN_CLASS = "SharingAccessTokenAuthentication"
PASSWORD_CLASS = "SharingPasswordProtectedAuthentication"

# A key is "<repo-relative path>::<enclosing class and function>".
SINGLE_CLASS_CHECKS: dict[str, str] = {
    "products/product_analytics/backend/presentation/insight.py::InsightViewSet.dangerously_get_queryset": (
        "Skips the access-level list filter for token shares only. A password share keeps the filter, "
        "which can only remove insights, and its queryset is already limited to the shared insights."
    ),
}


def _names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Attribute):
            names.add(child.attr)
    return names


def _single_class_checks(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            scope = (*scope, node.name)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
            and len(node.args) == 2
        ):
            classes = _names(node.args[1])
            if TOKEN_CLASS in classes and PASSWORD_CLASS not in classes:
                found.append((".".join(scope), node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, ())
    return found


def test_sharing_authenticator_checks_admit_both_classes() -> None:
    scope = ScanScope.from_environment()
    violations: list[str] = []
    seen_keys: set[str] = set()
    for root in scope.roots(SCANNED_ROOTS):
        for path in (REPO_ROOT / root).rglob("*.py"):
            relative = path.relative_to(REPO_ROOT)
            if SKIPPED_PARTS & set(relative.parts) or relative.name.startswith("test_"):
                continue
            source = path.read_text(encoding="utf-8")
            if TOKEN_CLASS not in source:
                continue
            for qualname, line in _single_class_checks(ast.parse(source)):
                key = f"{relative.as_posix()}::{qualname}"
                seen_keys.add(key)
                if key not in SINGLE_CLASS_CHECKS:
                    violations.append(f"{relative.as_posix()}:{line} ({qualname})")

    assert not violations, (
        f"These checks test {TOKEN_CLASS} without {PASSWORD_CLASS}:\n  "
        + "\n  ".join(sorted(violations))
        + "\nSee the module docstring of this test for how to fix it."
    )
    stale = {key for key in SINGLE_CLASS_CHECKS if scope.covers(key.split("::")[0])} - seen_keys
    assert not stale, f"Remove these entries from SINGLE_CLASS_CHECKS, which no longer match a check: {sorted(stale)}"
