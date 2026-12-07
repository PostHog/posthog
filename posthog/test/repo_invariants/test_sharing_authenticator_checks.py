"""A check for a share link's authenticator admits both of them.

A share link authenticates through `SharingAccessTokenAuthentication` when it has no password and
through `SharingPasswordProtectedAuthentication` when it has one. Code that picks a share-only
serializer, queryset or limit by testing only the first class gives a password-protected share the
response meant for a project member.

The test flags an `isinstance` call, or a `type(...) is` comparison, that names the token class.
It passes when the same call, or another `isinstance` call joined to it by `or`, names the
password class. A check that names only the password class is allowed, because the password
authenticator has its own behavior, such as the unlock page. The test does not follow a tuple
of classes that is stored in a variable first.

To clear a violation, call `is_sharing_request(request)` from `posthog.auth`, or test both classes.
Add the scope to `SINGLE_CLASS_CHECKS` instead only when the check must tell the two apart, with the reason.

    pytest posthog/test/repo_invariants/test_sharing_authenticator_checks.py
"""

import ast
from pathlib import Path

import pytest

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


def _isinstance_classes(node: ast.AST) -> set[str] | None:
    if not (isinstance(node, ast.Call) and len(node.args) == 2):
        return None
    func = node.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    return _names(node.args[1]) if name == "isinstance" else None


def _type_is_classes(node: ast.AST) -> set[str] | None:
    if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Call)):
        return None
    left = node.left
    if not (isinstance(left.func, ast.Name) and left.func.id == "type"):
        return None
    if not all(isinstance(op, ast.Is | ast.Eq | ast.In) for op in node.ops):
        return None
    return set().union(*(_names(comparator) for comparator in node.comparators))


def _check_classes(node: ast.AST) -> set[str] | None:
    return _isinstance_classes(node) or _type_is_classes(node)


def _single_class_checks(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []

    def check(classes: set[str], lineno: int, scope: tuple[str, ...]) -> None:
        if TOKEN_CLASS in classes and PASSWORD_CLASS not in classes:
            found.append((".".join(scope), lineno))

    def visit(node: ast.AST, scope: tuple[str, ...], judged: bool = False) -> None:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            scope = (*scope, node.name)
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            operand_classes = [_check_classes(value) for value in node.values]
            check(set().union(*(classes for classes in operand_classes if classes)), node.lineno, scope)
            for value, classes in zip(node.values, operand_classes):
                visit(value, scope, judged=classes is not None)
            return
        if not judged:
            classes = _check_classes(node)
            if classes is not None:
                check(classes, getattr(node, "lineno", 0), scope)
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


@pytest.mark.parametrize(
    "source, flagged",
    [
        (f"isinstance(a, {TOKEN_CLASS})", True),
        (f"not isinstance(a, {TOKEN_CLASS})", True),
        (f"builtins.isinstance(a, {TOKEN_CLASS})", True),
        (f"type(a) is {TOKEN_CLASS}", True),
        (f"isinstance(a, {TOKEN_CLASS}) or isinstance(a, Other)", True),
        (f"x or (y and isinstance(a, {TOKEN_CLASS}))", True),
        (f"isinstance(a, {TOKEN_CLASS} | {PASSWORD_CLASS})", False),
        (f"isinstance(a, ({TOKEN_CLASS}, {PASSWORD_CLASS}))", False),
        (f"isinstance(a, {TOKEN_CLASS}) or isinstance(a, {PASSWORD_CLASS})", False),
        (f"isinstance(a, {PASSWORD_CLASS})", False),
    ],
)
def test_single_class_check_detection(source: str, flagged: bool) -> None:
    assert bool(_single_class_checks(ast.parse(source))) is flagged
