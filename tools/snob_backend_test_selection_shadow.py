#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "pytest-snob>=0.1.14",
# ]
# ///
"""Shadow backend test selection: Snob import graph + Django-aware heuristics.

Combines three strategies to maximize recall (no missed tests) while keeping
precision reasonable (don't run everything on every PR):

1. Snob (import graph) — catches direct and transitive import dependencies.
2. AST heuristics — catches Django API-client tests that reach code through
   URL routing, not imports.
3. Django-aware expansion — catches middleware, signal handlers, DB routers,
   model field changes, and other framework-level indirection that neither
   import graphs nor AST heuristics can see.

Validated against pytest-testmon runtime coverage data (PR #56370).
The import graph alone covers ~33% of real test dependencies. The AST
heuristics close the URL-dispatch gap (~4%). Django-aware expansion closes
signals, middleware, and same-app fallback gaps (~12%). FULL_RUN_PATTERNS covers
the rest of the framework-level indirection.

Known gap: a migration reaches no test through the import graph and matches no
full-run pattern, so a migration-only diff narrows to whatever else changed. That
is deliberate for now, not an oversight — forcing a full run on every migration
would cover a failure mode we have not actually observed, at the cost of the
narrowing on a very common kind of PR.

Outputs JSON to stdout. The "shadow" in the filename is historical — ci-backend's
turbo-discover job now acts on this output, so a test this misses is a test that does not
run on the PR. Recall beats precision: when in doubt, add a FULL_RUN_PATTERNS entry.
"""

from __future__ import annotations

import os
import re
import ast
import sys
import json
import difflib
import argparse
import warnings
import subprocess
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).parent.parent.resolve()
DURATIONS_PATH = REPO_ROOT / ".test_durations"
HIGH_FANOUT_PATH = Path(__file__).parent / "testmon_high_fanout_files.txt"
POSTMONO_ADAPTER = Path(__file__).parent / "postmono-posthog"
# The repo files this producer reads besides the diff and the Python sources it selects from. PostMono's producer
# registry reads this literal list by AST, so it must stay a list of plain strings.
PRODUCER_INPUTS = ["tools/testmon_high_fanout_files.txt", "pytest.ini"]
# The Django variants PostMono's suites read a subset for, in the order the evidence lists them.
POSTMONO_VARIANTS = ("core", "temporal", "poe", "compat")

LOCAL_ROOTS = ("posthog", "ee", "products", "common", "dags")
HTTP_METHODS = {"delete", "get", "head", "options", "patch", "post", "put"}
API_CLIENT_IMPORTS = {
    "django.test.Client",
    "django.test.client.Client",
    "rest_framework.test.APIClient",
    "rest_framework.test.APIRequestFactory",
}
API_SURFACE_PARTS = {"api", "presentation", "serializers", "views", "urls"}

# Files/patterns that force a full test run when changed.
FULL_RUN_PATTERNS = (
    # Python infrastructure
    "posthog/test/",
    "manage.py",
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
    "requirements-dev.txt",
    "pytest.ini",
    "mypy.ini",
    ".test_durations",
    # Un-quarantining must re-run the tests it un-skips, and the import graph can't
    # see that edge. turbo-discover.js documents this as a live invariant.
    ".test_quarantine.json",
    # CI / Docker infrastructure
    ".depot/workflows/ci-backend.yml",
    # A new path in the events_json list has to run on the PR that adds it.
    ".github/new-events-schema-targets.txt",
    ".github/clickhouse-versions.json",
    "docker-compose",
    "docker/clickhouse/",
    "bin/wait-for-docker",
    "bin/ci-wait-for-docker",
    # Non-Python files that affect generated Python code or test behavior
    # A data file the host guards read at runtime, so a change to it is a behavior change
    "posthog/security/crosslang/",
    # The AI event limits, which get_ai_event_limits reads at runtime, so a change to them is a behavior change
    "products/ai_observability/shared/crosslang/",
    # The flag_evaluations TTL, which sql.py reads at import time, so a change to it is a behavior change
    "posthog/models/flag_evaluations/crosslang/",
    # Django reads this file at settings time to route each product app to its database,
    # so a change to it can break any test while no Python file changes.
    "products/db_routing.yaml",
    # Python runs this file before it loads any product module, so a change to it reaches every product test.
    "products/__init__.py",
    # Django renders this Markdown at runtime, and no import edge leads from it to test_urls.py.
    "posthog/templates/llms_txt.md",
    "frontend/src/queries/schema.json",
    "frontend/src/products.json",
    "frontend/public/email/",
    "rust/feature-flags/src/properties/property_models.rs",
    "common/plugin_transpiler/src",
    "common/log-scrubbing/",
    # Both HogQL parsers and the HogQL VM: no Python import edge reaches them, but they
    # change what every HogQL query evaluates to.
    "common/hogql_parser/",
    "rust/hogql/parser/",
    "common/hogvm/",
    # The personhog gRPC stubs are an installed package, so the import graph has no edge from
    # `personhog.*` to these files. Every personhog_client consumer depends on them.
    "packages/personhog-proto/",
)

SETTINGS_DIR = "posthog/settings/"
REPO_INVARIANTS_DIR = "posthog/test/repo_invariants/"
# A settings statement may only call these, so evaluating it cannot change any other state.
INERT_SETTINGS_CALLS = frozenset(
    {
        "bool",
        "dict",
        "float",
        "frozenset",
        "get_from_env",
        "get_list",
        "get_set",
        "int",
        "len",
        "list",
        "max",
        "min",
        "os.environ.get",
        "os.getenv",
        "set",
        "str",
        "timedelta",
        "tuple",
    }
)
REPO_CHECKS_ONLY_PATHS = (
    REPO_INVARIANTS_DIR,
    "posthog/temporal/workflow_catalog.json",
)
INERT_TYPE_CASTS = frozenset({"bool", "float", "int", "json.loads", "list", "str", "str_to_bool", "str_to_int_set"})
_INERT_EXPRESSION_NODES = (
    ast.Constant,
    ast.Name,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.BinOp,
    ast.UnaryOp,
    ast.BoolOp,
    ast.Compare,
    ast.IfExp,
    ast.JoinedStr,
    ast.FormattedValue,
    ast.Subscript,
    ast.Slice,
)
DJANGO_GLOBAL_SETTINGS = frozenset(
    """
    ABSOLUTE_URL_OVERRIDES ADMINS ALLOWED_HOSTS APPEND_SLASH AUTHENTICATION_BACKENDS
    AUTH_PASSWORD_VALIDATORS AUTH_USER_MODEL CACHES CACHE_MIDDLEWARE_ALIAS CACHE_MIDDLEWARE_KEY_PREFIX
    CACHE_MIDDLEWARE_SECONDS CSRF_COOKIE_AGE CSRF_COOKIE_DOMAIN CSRF_COOKIE_HTTPONLY CSRF_COOKIE_NAME
    CSRF_COOKIE_PATH CSRF_COOKIE_SAMESITE CSRF_COOKIE_SECURE CSRF_FAILURE_VIEW CSRF_HEADER_NAME
    CSRF_TRUSTED_ORIGINS CSRF_USE_SESSIONS DATABASES DATABASE_ROUTERS DATA_UPLOAD_MAX_MEMORY_SIZE
    DATA_UPLOAD_MAX_NUMBER_FIELDS DATA_UPLOAD_MAX_NUMBER_FILES DATETIME_FORMAT DATETIME_INPUT_FORMATS
    DATE_FORMAT DATE_INPUT_FORMATS DEBUG DEBUG_PROPAGATE_EXCEPTIONS DECIMAL_SEPARATOR DEFAULT_AUTO_FIELD
    DEFAULT_CHARSET DEFAULT_EXCEPTION_REPORTER DEFAULT_EXCEPTION_REPORTER_FILTER DEFAULT_FROM_EMAIL
    DEFAULT_INDEX_TABLESPACE DEFAULT_TABLESPACE DISALLOWED_USER_AGENTS EMAIL_BACKEND EMAIL_HOST
    EMAIL_HOST_PASSWORD EMAIL_HOST_USER EMAIL_PORT EMAIL_SSL_CERTFILE EMAIL_SSL_KEYFILE
    EMAIL_SUBJECT_PREFIX EMAIL_TIMEOUT EMAIL_USE_LOCALTIME EMAIL_USE_SSL EMAIL_USE_TLS
    FILE_UPLOAD_DIRECTORY_PERMISSIONS FILE_UPLOAD_HANDLERS FILE_UPLOAD_MAX_MEMORY_SIZE
    FILE_UPLOAD_PERMISSIONS FILE_UPLOAD_TEMP_DIR FIRST_DAY_OF_WEEK FIXTURE_DIRS FORCE_SCRIPT_NAME
    FORMAT_MODULE_PATH FORMS_URLFIELD_ASSUME_HTTPS FORM_RENDERER IGNORABLE_404_URLS INSTALLED_APPS
    INTERNAL_IPS LANGUAGES LANGUAGES_BIDI LANGUAGE_CODE LANGUAGE_COOKIE_AGE LANGUAGE_COOKIE_DOMAIN
    LANGUAGE_COOKIE_HTTPONLY LANGUAGE_COOKIE_NAME LANGUAGE_COOKIE_PATH LANGUAGE_COOKIE_SAMESITE
    LANGUAGE_COOKIE_SECURE LOCALE_PATHS LOGGING LOGGING_CONFIG LOGIN_REDIRECT_URL LOGIN_URL
    LOGOUT_REDIRECT_URL MANAGERS MEDIA_ROOT MEDIA_URL MESSAGE_STORAGE MIDDLEWARE MIGRATION_MODULES
    MONTH_DAY_FORMAT NUMBER_GROUPING PASSWORD_HASHERS PASSWORD_RESET_TIMEOUT PREPEND_WWW SECRET_KEY
    SECRET_KEY_FALLBACKS SECURE_CONTENT_TYPE_NOSNIFF SECURE_CROSS_ORIGIN_OPENER_POLICY SECURE_CSP
    SECURE_CSP_REPORT_ONLY SECURE_HSTS_INCLUDE_SUBDOMAINS SECURE_HSTS_PRELOAD SECURE_HSTS_SECONDS
    SECURE_PROXY_SSL_HEADER SECURE_REDIRECT_EXEMPT SECURE_REFERRER_POLICY SECURE_SSL_HOST
    SECURE_SSL_REDIRECT SERVER_EMAIL SESSION_CACHE_ALIAS SESSION_COOKIE_AGE SESSION_COOKIE_DOMAIN
    SESSION_COOKIE_HTTPONLY SESSION_COOKIE_NAME SESSION_COOKIE_PATH SESSION_COOKIE_SAMESITE
    SESSION_COOKIE_SECURE SESSION_ENGINE SESSION_EXPIRE_AT_BROWSER_CLOSE SESSION_FILE_PATH
    SESSION_SAVE_EVERY_REQUEST SESSION_SERIALIZER SHORT_DATETIME_FORMAT SHORT_DATE_FORMAT
    SIGNED_COOKIE_LEGACY_SALT_FALLBACK SIGNING_BACKEND SILENCED_SYSTEM_CHECKS STATICFILES_DIRS
    STATICFILES_FINDERS STATIC_ROOT STATIC_URL STORAGES TASKS TEMPLATES TEST_NON_SERIALIZED_APPS
    TEST_RUNNER THOUSAND_SEPARATOR TIME_FORMAT TIME_INPUT_FORMATS TIME_ZONE URLIZE_ASSUME_HTTPS
    USE_BLANK_CHOICE_DASH USE_I18N USE_THOUSAND_SEPARATOR USE_TZ USE_X_FORWARDED_HOST
    USE_X_FORWARDED_PORT WSGI_APPLICATION X_FRAME_OPTIONS YEAR_MONTH_FORMAT
    """.split()
)

# Patterns that indicate "broad API tests needed" but not full suite.
# These are Django infrastructure files reached through settings/framework
# machinery rather than imports — testmon shows they affect many tests.
MIDDLEWARE_PATTERNS = ("middleware",)
DB_ROUTER_PATTERNS = ("db_router", "product_db_config")
DRF_REQUEST_PIPELINE_FILES = frozenset(
    {
        "posthog/auth.py",
        "posthog/exceptions.py",
        "posthog/ip_restrictions.py",
        "posthog/permissions.py",
        "posthog/rate_limit.py",
        "posthog/renderers.py",
    }
)

# Django signal connection patterns in source code
SIGNAL_CONNECT_NAMES = {
    "pre_save",
    "post_save",
    "pre_delete",
    "post_delete",
    "m2m_changed",
    "pre_init",
    "post_init",
    "pre_migrate",
    "post_migrate",
    "request_started",
    "request_finished",
    "got_request_exception",
}
SIGNAL_RECEIVER_DECORATORS = frozenset({"receiver", "mutable_receiver"})

MAX_CHANGED_FILES = 50


@dataclass(frozen=True)
class TestFeatures:
    path: str
    imports_api_client: bool = False
    calls_http_client: bool = False
    uses_api_url: bool = False
    uses_reverse: bool = False
    uses_temporal: bool = False
    uses_celery: bool = False
    uses_clickhouse: bool = False
    api_tokens: tuple[str, ...] = ()

    @property
    def is_django_api_test(self) -> bool:
        return self.imports_api_client or self.uses_api_url or self.uses_reverse or self.calls_http_client


@dataclass
class AstSelection:
    tests: list[str] = field(default_factory=list)
    groups: dict[str, list[str]] = field(default_factory=dict)
    full_run_reasons: list[str] = field(default_factory=list)
    classified_test_count: int = 0


def _is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.endswith(".py") and (name.startswith("test_") or name.startswith("eval_"))


def _iter_python_files() -> list[str]:
    files: list[str] = []
    for root in LOCAL_ROOTS:
        base = REPO_ROOT / root
        if not base.exists():
            continue
        for path in base.rglob("*.py"):
            if "__pycache__" not in path.parts:
                files.append(str(path.relative_to(REPO_ROOT)))
    return sorted(files)


def _read_tree(path: str) -> ast.AST | None:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            return ast.parse((REPO_ROOT / path).read_text(), filename=path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _name_from_node(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name_from_node(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


@dataclass(frozen=True, kw_only=True, slots=True)
class _SourceFacts:
    strings: set[str]
    imports: set[str]
    calls: list[ast.Call]


def _strings_imports_and_calls(tree: ast.AST) -> _SourceFacts:
    """ast.walk spends most of its time in the generators of ast.iter_child_nodes, so this
    reads node._fields directly. It visits nodes in a different order than ast.walk, which
    is safe because the caller treats the results as unordered."""
    strings: set[str] = set()
    imports: set[str] = set()
    calls: list[ast.Call] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str):
                strings.add(node.value)
            continue
        if isinstance(node, ast.Call):
            calls.append(node)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
            for alias in node.names:
                imports.add(f"{node.module}.{alias.name}")
        for name in node._fields:
            value = getattr(node, name, None)
            if isinstance(value, list):
                stack.extend(item for item in value if isinstance(item, ast.AST))
            elif isinstance(value, ast.AST):
                stack.append(value)
    return _SourceFacts(strings=strings, imports=imports, calls=calls)


def _normal_tokens(value: str) -> set[str]:
    tokens = {value}
    tokens.add(value.replace("_", "-"))
    tokens.add(value.replace("-", "_"))
    if value.endswith("s"):
        tokens.add(value[:-1])
    else:
        tokens.add(f"{value}s")
    return {token for token in tokens if len(token) > 2}


def _tokens_from_name(value: str) -> set[str]:
    tokens = set(_normal_tokens(value))
    for part in value.replace("-", "_").split("_"):
        tokens.update(_normal_tokens(part))
    return tokens


def _api_tokens_from_strings(strings: set[str]) -> tuple[str, ...]:
    tokens: set[str] = set()
    for value in strings:
        if "/api/" not in value and not value.startswith("/api"):
            continue
        for part in value.replace("?", "/").replace("&", "/").split("/"):
            clean = part.strip("{}:@?&=").replace("-", "_")
            if clean and clean not in {"api", "projects", "environments", "current", "team_id", "project_id"}:
                tokens.update(_normal_tokens(clean))
    return tuple(sorted(tokens))


def _load_high_fanout_files() -> frozenset[str]:
    """Load the list of files that testmon shows affecting >50% of all tests.

    Generated from testmon runtime coverage data. Any change to these files
    should trigger a full test run because the selector can't narrow down
    which tests are actually affected.
    """
    if not HIGH_FANOUT_PATH.exists():
        return frozenset()
    return frozenset(line.strip() for line in HIGH_FANOUT_PATH.read_text().splitlines() if line.strip())


def _is_signal_handler_file(path: str) -> bool:
    """Detect files that connect Django signals (reached via AppConfig.ready(), not imports)."""
    tree = _read_tree(path)
    if tree is None:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "connect":
            receiver = _name_from_node(node.value)
            if any(sig in receiver for sig in SIGNAL_CONNECT_NAMES):
                return True
        elif isinstance(node, ast.ImportFrom) and node.module == "django.dispatch":
            if any(alias.name == "receiver" for alias in node.names):
                return True
        elif isinstance(node, ast.Call) and _name_from_node(node.func).split(".")[-1] in SIGNAL_RECEIVER_DECORATORS:
            return True
    name = PurePosixPath(path).name
    return "signal" in name


def _is_middleware_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return any(pattern in name for pattern in MIDDLEWARE_PATTERNS)


def _is_db_router_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return any(pattern in name for pattern in DB_ROUTER_PATTERNS)


def _django_app_for_path(path: str) -> str | None:
    """Return the Django app directory for a file path.

    For products: products/<name>/backend/
    For posthog: posthog/<subpackage>/
    For ee: ee/<subpackage>/
    """
    parts = PurePosixPath(path).parts
    if parts[0] == "products" and len(parts) >= 3:
        return str(PurePosixPath(*parts[:3]))
    if parts[0] in ("posthog", "ee") and len(parts) >= 2:
        return str(PurePosixPath(*parts[:2]))
    return None


def _find_tests_in_app(app_dir: str, all_test_files: set[str]) -> set[str]:
    """Find all test files belonging to the same Django app."""
    prefix = app_dir + "/" if not app_dir.endswith("/") else app_dir
    return {f for f in all_test_files if f.startswith(prefix)}


def classify_test_file(path: str) -> TestFeatures:
    tree = _read_tree(path)
    if tree is None:
        return TestFeatures(path=path)

    facts = _strings_imports_and_calls(tree)
    calls_http_client = False
    uses_reverse = False

    for node in facts.calls:
        function_name = _name_from_node(node.func)
        if function_name.endswith(".reverse") or function_name == "reverse":
            uses_reverse = True
        if isinstance(node.func, ast.Attribute) and node.func.attr in HTTP_METHODS:
            receiver = _name_from_node(node.func.value)
            if receiver.endswith("client") or ".client" in receiver:
                calls_http_client = True

    imports_api_client = bool(facts.imports & API_CLIENT_IMPORTS)
    uses_api_url = any("/api/" in value or value.startswith("/api") for value in facts.strings)
    lower_imports = " ".join(sorted(facts.imports)).lower()
    lower_path = path.lower()

    api_tokens = set(_api_tokens_from_strings(facts.strings))
    if path.startswith("posthog/api/test/"):
        api_tokens.update(_tokens_from_name(PurePosixPath(path).stem.removeprefix("test_")))

    return TestFeatures(
        path=path,
        imports_api_client=imports_api_client,
        calls_http_client=calls_http_client,
        uses_api_url=uses_api_url,
        uses_reverse=uses_reverse,
        uses_temporal="temporal" in lower_path or "temporalio" in lower_imports,
        uses_celery="celery" in lower_path or "celery" in lower_imports,
        uses_clickhouse="clickhouse" in lower_path or "clickhouse" in lower_imports,
        api_tokens=tuple(sorted(api_tokens)),
    )


def classify_tests() -> dict[str, TestFeatures]:
    paths = [path for path in _iter_python_files() if _is_test_file(path)]
    # Fork makes each worker inherit module state such as a reassigned REPO_ROOT, which
    # spawn and forkserver would re-import from scratch.
    with ProcessPoolExecutor(mp_context=multiprocessing.get_context("fork")) as pool:
        return dict(zip(paths, pool.map(classify_test_file, paths, chunksize=64)))


def changed_files_from_git(base_ref: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def normalize_repo_path(path: str) -> str:
    path_obj = Path(path)
    if path_obj.is_absolute():
        try:
            return str(path_obj.resolve().relative_to(REPO_ROOT.resolve()))
        except ValueError:
            return path
    return str(PurePosixPath(path))


def _product_name(path: str) -> str | None:
    parts = PurePosixPath(path).parts
    if len(parts) >= 3 and parts[0] == "products":
        return parts[1]
    return None


def _is_api_surface_change(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if path.startswith("posthog/api/"):
        return True
    if len(parts) >= 4 and parts[0] == "products" and parts[2] == "backend":
        return bool(set(parts[3:]) & API_SURFACE_PARTS)
    return False


def _tokens_for_changed_file(path: str) -> set[str]:
    pure = PurePosixPath(path)
    tokens: set[str] = set()
    tokens.update(_tokens_from_name(pure.stem.removeprefix("test_")))
    product = _product_name(path)
    if product:
        tokens.update(_normal_tokens(product))
    return tokens


def _candidate_conventional_tests(path: str) -> list[str]:
    pure = PurePosixPath(path)
    if pure.suffix != ".py":
        return []

    test_name = f"test_{pure.stem}.py"
    candidates = [
        pure.parent / test_name,
        pure.parent / "test" / test_name,
        pure.parent / "tests" / test_name,
    ]

    product = _product_name(path)
    if product:
        candidates.extend(
            [
                PurePosixPath("products") / product / "backend" / "test" / test_name,
                PurePosixPath("products") / product / "backend" / "tests" / test_name,
            ]
        )

    return [str(candidate) for candidate in candidates if (REPO_ROOT / candidate).is_file()]


def _snapshot_owner_tests(path: str, all_test_files: set[str]) -> list[str]:
    pure = PurePosixPath(path)
    if pure.suffix != ".ambr" or pure.parent.name != "__snapshots__":
        return []
    test_dir = pure.parent.parent
    sibling = test_dir / f"{pure.name.split('.', 1)[0]}.py"
    if (REPO_ROOT / sibling).is_file():
        return [str(sibling)]
    return sorted(test for test in all_test_files if PurePosixPath(test).parent == test_dir)


def _pytest_ignored_prefixes() -> tuple[str, ...]:
    """The --ignore paths in pytest.ini. pytest skips them when it walks a directory, but it still collects a file
    that it gets by name, so a selected file under one of them fails collection."""
    config = REPO_ROOT / "pytest.ini"
    if not config.is_file():
        return ()
    return tuple(f"{path.rstrip('/')}/" for path in re.findall(r"--ignore[= ](\S+)", config.read_text()))


def _runnable_test_files(paths: list[str] | set[str]) -> list[str]:
    ignored = _pytest_ignored_prefixes()
    return sorted(path for path in paths if (REPO_ROOT / path).is_file() and not path.startswith(ignored))


def _add_group(groups: dict[str, set[str]], name: str, tests: list[str] | set[str]) -> None:
    if not tests:
        return
    groups.setdefault(name, set()).update(tests)


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True)


def _git_grep_patterns(names: list[str] | set[str]) -> list[str]:
    return ["-w", "-F", *(arg for name in sorted(names) for arg in ("-e", name))]


def _is_repo_invariants_baseline(path: str) -> bool:
    pure = PurePosixPath(path)
    return f"{pure.parent}/" == REPO_INVARIANTS_DIR and pure.suffix == ".txt"


def _conftest_reaches_django_matrix(path: str) -> bool:
    """A product conftest loads only for the tests below it, which run in the product matrix,
    unless the Temporal leg's product suites sit below it too."""
    pure = PurePosixPath(path)
    if pure.name != "conftest.py":
        return False
    if not path.startswith("products/"):
        return True
    directory = f"{pure.parent}/"
    return any(root.startswith(directory) or directory.startswith(root) for root in _TEMPORAL_PREFIXES)


def _inert_assignment_name(statement: ast.stmt) -> str | None:
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
        target = statement.targets[0]
    elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
        target = statement.target
    else:
        return None
    if not isinstance(target, ast.Name) or target.id in DJANGO_GLOBAL_SETTINGS:
        return None
    if not _is_inert_expression(statement.value):
        return None
    if isinstance(statement, ast.AnnAssign) and not _is_inert_expression(statement.annotation):
        return None
    return target.id


def _is_inert_keyword(keyword: ast.keyword) -> bool:
    if keyword.arg is None or keyword.arg == "key":
        return False
    if keyword.arg == "type_cast":
        return ast.unparse(keyword.value) in INERT_TYPE_CASTS
    return _is_inert_expression(keyword.value)


def _is_inert_expression(node: ast.expr) -> bool:
    if isinstance(node, ast.Call):
        return (
            ast.unparse(node.func) in INERT_SETTINGS_CALLS
            and all(not isinstance(arg, ast.Starred) and _is_inert_expression(arg) for arg in node.args)
            and all(_is_inert_keyword(keyword) for keyword in node.keywords)
        )
    if isinstance(node, ast.Name):
        return isinstance(node.ctx, ast.Load)
    if not isinstance(node, _INERT_EXPRESSION_NODES):
        return False
    return all(
        isinstance(child, (ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop))
        or (isinstance(child, ast.expr) and _is_inert_expression(child))
        for child in ast.iter_child_nodes(node)
    )


def _added_settings_names(path: str, base_ref: str) -> list[str] | None:
    """The names a settings module newly assigns, or None when the diff changes anything else."""
    base = _git("show", f"{base_ref}:{path}")
    if base.returncode != 0:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            base_body = ast.parse(base.stdout).body
            head_body = ast.parse((REPO_ROOT / path).read_text()).body
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return None
    matcher = difflib.SequenceMatcher(
        a=[ast.dump(statement) for statement in base_body],
        b=[ast.dump(statement) for statement in head_body],
        autojunk=False,
    )
    names: list[str] = []
    for tag, _base_start, _base_end, head_start, head_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag != "insert":
            return None
        for statement in head_body[head_start:head_end]:
            name = _inert_assignment_name(statement)
            if name is None:
                return None
            names.append(name)
    return names


def _settings_namespace(name: str) -> str:
    return name.lstrip("_").split("_", 1)[0]


def _framework_namespaces(new_names: set[str]) -> set[str] | None:
    """Namespaces of existing settings that no code outside posthog/settings/ reads. Django or a
    library reads those by name (CSRF_*, CELERY_*, SOCIAL_AUTH_*), so a new name there can change
    behavior that no import edge shows."""
    namespaces = {_settings_namespace(name) for name in new_names}
    existing: set[str] = set()
    for module in sorted((REPO_ROOT / SETTINGS_DIR).rglob("*.py")):
        tree = _read_tree(str(module.relative_to(REPO_ROOT)))
        if not isinstance(tree, ast.Module):
            return None
        for statement in tree.body:
            targets = statement.targets if isinstance(statement, ast.Assign) else []
            if isinstance(statement, (ast.AnnAssign, ast.AugAssign)):
                targets = [statement.target]
            for target in targets:
                if isinstance(target, ast.Name) and _settings_namespace(target.id) in namespaces:
                    existing.add(target.id)
    existing -= new_names
    if not existing:
        return set()
    read = _git("grep", "-h", "-o", *_git_grep_patterns(existing), "--", ".", f":(exclude){SETTINGS_DIR}")
    if read.returncode not in (0, 1):
        return None
    return {_settings_namespace(name) for name in existing - set(read.stdout.split())}


def _settings_change_is_inert(path: str, base_ref: str, changed_files: list[str]) -> bool:
    """True when the diff only adds settings that nothing read before it: each new top-level name
    did not exist at the merge base, and only files this diff changes read it, so the selection
    of those files covers it. Anything the check cannot prove returns False."""
    names = _added_settings_names(path, base_ref)
    if names is None:
        return False
    if not names:
        return True
    existed = _git("grep", "-q", *_git_grep_patterns(names), base_ref, "--", SETTINGS_DIR)
    if existed.returncode != 1:
        return False
    changed = set(changed_files)
    for name in names:
        readers = _git("grep", "-l", *_git_grep_patterns([name]), "--", ".", f":(exclude){SETTINGS_DIR}")
        if readers.returncode != 0:
            return False
        reader_paths = set(readers.stdout.split())
        if not reader_paths <= changed:
            return False
    framework = _framework_namespaces(set(names))
    if framework is None:
        return False
    return not framework & {_settings_namespace(name) for name in names}


def _full_run_reason(path: str, base_ref: str | None, changed_files: list[str]) -> str | None:
    if _is_repo_invariants_baseline(path):
        return None
    if path.startswith(SETTINGS_DIR) and PurePosixPath(path).name != "owners.yaml":
        if path.endswith(".py") and base_ref is not None and _settings_change_is_inert(path, base_ref, changed_files):
            return None
        return f"{path} changes Django settings beyond adding new, unread names"
    if _conftest_reaches_django_matrix(path):
        return f"{path} is a conftest that the Django matrix loads"
    for pattern in FULL_RUN_PATTERNS:
        if pattern in path:
            return f"{path} matches full-run pattern {pattern}"
    return None


def ast_select_tests(
    changed_files: list[str], features_by_path: dict[str, TestFeatures], base_ref: str | None = None
) -> AstSelection:
    groups: dict[str, set[str]] = {}
    full_run_reasons: list[str] = []
    all_test_files = set(features_by_path.keys())
    repo_invariants_baseline_changed = any(_is_repo_invariants_baseline(path) for path in changed_files)
    changed_files = [path for path in changed_files if not path.startswith(REPO_CHECKS_ONLY_PATHS)]

    # ── 1. Changed test files themselves ─────────────────────────────
    changed_tests = _runnable_test_files([path for path in changed_files if _is_test_file(path)])
    _add_group(groups, "changed_tests", changed_tests)

    # Only the guards in posthog/test/repo_invariants/ read their baseline files.
    if repo_invariants_baseline_changed:
        _add_group(
            groups,
            "repo_invariants_baselines",
            _runnable_test_files([path for path in all_test_files if path.startswith(REPO_INVARIANTS_DIR)]),
        )

    snapshot_owners: set[str] = set()
    for path in changed_files:
        snapshot_owners.update(_snapshot_owner_tests(path, all_test_files))
    _add_group(groups, "snapshot_owners", _runnable_test_files(snapshot_owners))

    # ── 2. Conventional test neighbors (test_<name>.py next to <name>.py) ─
    conventional: set[str] = set()
    for path in changed_files:
        conventional.update(_candidate_conventional_tests(path))
    _add_group(groups, "conventional_neighbors", conventional)

    # ── 3. Full-run pattern detection + API surface classification ───
    product_api_changes: dict[str, set[str]] = {}
    posthog_api_tokens: set[str] = set()

    changed_prod_files = [p for p in changed_files if not _is_test_file(p) and p.endswith(".py")]
    high_fanout = _load_high_fanout_files()

    for path in changed_files:
        if not _is_test_file(path) and not _snapshot_owner_tests(path, all_test_files):
            reason = _full_run_reason(path, base_ref, changed_files)
            if reason:
                full_run_reasons.append(reason)
            if path in high_fanout:
                full_run_reasons.append(f"{path} is a high-fanout file (testmon: >50% of tests)")

        if not _is_api_surface_change(path):
            continue

        product = _product_name(path)
        if product:
            product_api_changes.setdefault(product, set()).update(_tokens_for_changed_file(path))
        else:
            posthog_api_tokens.update(_tokens_for_changed_file(path))

    # Too many changed files — signal that full run is warranted
    if len(changed_prod_files) > MAX_CHANGED_FILES:
        full_run_reasons.append(f"too many changed files ({len(changed_prod_files)} > {MAX_CHANGED_FILES})")

    # ── 4. Product API client tests (URL dispatch heuristic) ───────���─
    for product, tokens in sorted(product_api_changes.items()):
        product_prefix = f"products/{product}/"
        product_tests = [
            path
            for path, features in features_by_path.items()
            if path.startswith(product_prefix) and features.is_django_api_test
        ]
        _add_group(groups, f"product_api_client:{product}", product_tests)

        token_tests = [
            path
            for path, features in features_by_path.items()
            if path.startswith(product_prefix) and set(features.api_tokens).intersection(tokens)
        ]
        _add_group(groups, f"product_api_route_tokens:{product}", token_tests)

    if posthog_api_tokens:
        api_tests = [
            path
            for path, features in features_by_path.items()
            if path.startswith("posthog/api/test/") and features.is_django_api_test
        ]
        token_tests = [
            path
            for path, features in features_by_path.items()
            if path.startswith("posthog/api/test/") and set(features.api_tokens).intersection(posthog_api_tokens)
        ]
        _add_group(groups, "posthog_api_route_tokens", token_tests)
        if not token_tests:
            _add_group(groups, "posthog_api_client_fallback", api_tests)

    # ── 5. Temporal / ClickHouse broad matching ──────────────────────
    if any("temporal" in path for path in changed_files):
        _add_group(
            groups,
            "temporal",
            {path for path, features in features_by_path.items() if features.uses_temporal},
        )

    if any("clickhouse" in path for path in changed_files):
        _add_group(
            groups,
            "clickhouse",
            {path for path, features in features_by_path.items() if features.uses_clickhouse},
        )

    # ── 6. Signal handler expansion ──────────────────────────────────
    # Testmon shows signal handlers affect hundreds of tests through
    # Django's dispatch mechanism. When a signal handler file changes,
    # include all API-client tests in the same app (the models emitting
    # signals are exercised through API endpoints).
    for path in changed_prod_files:
        if _is_signal_handler_file(path):
            app = _django_app_for_path(path)
            if app:
                app_tests = _find_tests_in_app(app, all_test_files)
                _add_group(groups, f"signal_handler_app:{app}", app_tests)
            # Signal handlers often affect tests across apps too — include
            # all API-client tests as a conservative fallback
            api_client_tests = {p for p, f in features_by_path.items() if f.is_django_api_test}
            _add_group(groups, "signal_handler_api_tests", api_client_tests)

    # ── 7. Middleware expansion ───────────────────────────────────────
    # Middleware runs on every request. If changed, include all tests
    # that make HTTP requests (API-client tests).
    if any(_is_middleware_file(path) for path in changed_prod_files):
        api_client_tests = {p for p, f in features_by_path.items() if f.is_django_api_test}
        _add_group(groups, "middleware_api_tests", api_client_tests)

    if any(path in DRF_REQUEST_PIPELINE_FILES for path in changed_prod_files):
        api_client_tests = {p for p, f in features_by_path.items() if f.is_django_api_test}
        _add_group(groups, "drf_request_pipeline_api_tests", api_client_tests)

    # ── 8. DB router expansion ───────────────────────────────────────
    # DB routers affect query routing for every ORM operation. Testmon
    # shows product_db_router.py affects 20k tests. Conservative: include
    # all API-client tests.
    if any(_is_db_router_file(path) for path in changed_prod_files):
        api_client_tests = {p for p, f in features_by_path.items() if f.is_django_api_test}
        _add_group(groups, "db_router_api_tests", api_client_tests)

    # ── 9. Same-app fallback ─────────────────────────────────────────
    # For any changed production file, include all tests in the same
    # Django app. This catches model field changes, admin changes, and
    # other intra-app dependencies that the import graph misses.
    for path in changed_prod_files:
        if _is_test_file(path):
            continue
        app = _django_app_for_path(path)
        if app:
            app_tests = _find_tests_in_app(app, all_test_files)
            if app_tests:
                _add_group(groups, f"same_app:{app}", app_tests)

    sorted_groups = {name: sorted(tests) for name, tests in sorted(groups.items())}
    all_tests = sorted({test for tests in sorted_groups.values() for test in tests})
    return AstSelection(
        tests=all_tests,
        groups=sorted_groups,
        full_run_reasons=sorted(full_run_reasons),
        classified_test_count=len(features_by_path),
    )


def snob_select_tests(changed_files: list[str]) -> dict[str, Any]:
    changed_py_files = [path for path in changed_files if path.endswith(".py")]
    if not changed_py_files:
        return {"status": "ok", "tests": [], "count": 0}

    try:
        import snob_lib  # ty: ignore[unresolved-import]
    except ImportError as exc:
        return {"status": "error", "error": f"could not import snob_lib: {exc}", "tests": [], "count": 0}

    try:
        tests = _runnable_test_files({normalize_repo_path(str(test)) for test in snob_lib.get_tests(changed_py_files)})
    except Exception as exc:
        return {"status": "error", "error": f"snob_lib.get_tests failed: {exc}", "tests": [], "count": 0}

    return {"status": "ok", "tests": tests, "count": len(tests)}


def load_durations() -> dict[str, float]:
    if not DURATIONS_PATH.exists():
        return {}
    try:
        raw = json.loads(DURATIONS_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    return {str(key): float(value) for key, value in raw.items()}


def estimate_duration(test_files: list[str], durations: dict[str, float]) -> float:
    test_file_set = set(test_files)
    total = 0.0
    for test_id, duration in durations.items():
        file_part = test_id.split("::", 1)[0]
        if file_part in test_file_set:
            total += duration
    return total


_TEMPORAL_PREFIXES = ("posthog/temporal/", "products/signals/backend/emission/")
_POE_PREFIXES = (
    "posthog/clickhouse/",
    "ee/clickhouse/",
)
_CORE_IGNORED_PREFIXES = ("posthog/dags/", "common/hogvm/python/test/", "posthog/test/repo_invariants/")


def segments_for_test_file(path: str) -> frozenset[str]:
    """Which Django matrix segments run a given test file. Mirrors the Core/POE/Temporal
    partition of the pytest invocations in ci-backend.yml — POE files run in both the
    Core matrix and the legacy-mode safeguard matrix (the allowlist that keeps the joined
    person mode covered), so they belong to both segments. An empty
    result means no narrowable matrix runs the file (a product/turbo test, or an explicitly
    ignored path). Compat is not a segment here: it re-runs POE-scope files against older
    ClickHouse servers, so it adds no files to the universe this partitions."""
    if path.startswith(_TEMPORAL_PREFIXES):
        return frozenset({"temporal"})
    if path.startswith(_CORE_IGNORED_PREFIXES):
        return frozenset()
    if path.startswith(_POE_PREFIXES):
        return frozenset({"core", "poe"})
    if path.startswith(("posthog/", "ee/")):
        return frozenset({"core"})
    return frozenset()


def compat_prefixes() -> tuple[str, ...]:
    """Path prefixes the ClickHouse compat matrix re-runs, from the same env var that
    feeds its pytest invocation, so widening one cannot silently under-select the other."""
    return tuple(f"{target.rstrip('/')}/" for target in os.environ.get("CLICKHOUSE_COMPAT_PYTEST_TARGETS", "").split())


def selected_files_by_segment(test_files: list[str]) -> dict[str, list[str]]:
    """Selected test files per Django matrix segment. turbo-discover.js hands each list
    to the matching pytest invocation, so a file that lands in no segment runs nowhere.
    Compat overlaps the POE scope rather than partitioning with it, so it is collected
    alongside the Core/POE/Temporal partition instead of inside it."""
    prefixes = compat_prefixes()
    by_segment: dict[str, list[str]] = {"core": [], "poe": [], "temporal": [], "compat": []}
    for path in test_files:
        for segment in segments_for_test_file(path):
            by_segment[segment].append(path)
        if prefixes and path.startswith(prefixes):
            by_segment["compat"].append(path)
    return by_segment


def selected_seconds_by_segment(test_files: list[str], durations: dict[str, float]) -> dict[str, int]:
    """Selected test-execution seconds per Django matrix segment.
    turbo-discover.js runs these through its shard sizing, so a narrowed run gets the same
    per-shard budget as a full one instead of a fixed single shard. POE files count in both
    core and poe, matching the two matrix legs that run them."""
    return {
        segment: round(estimate_duration([f for f in test_files if segment in segments_for_test_file(f)], durations))
        for segment in ("core", "poe", "temporal")
    }


def selected_seconds_by_suite(test_files: list[str], durations: dict[str, float]) -> dict[str, int]:
    return {
        "django": round(estimate_duration([f for f in test_files if segments_for_test_file(f)], durations)),
        "product": round(estimate_duration([f for f in test_files if _product_name(f)], durations)),
    }


def narrowable_baseline_seconds(durations: dict[str, float]) -> float:
    """Total test-execution seconds across the Core/POE/Temporal universe that
    selection can narrow. Excludes product/turbo tests, which run regardless of selection,
    so this is the honest denominator for how much a run skipped. This is raw pytest
    execution time from the sharding-balance file — it is not real CI minutes (no per-job
    overhead, setup, or concurrency); the minutes model lives downstream in the dashboard."""
    total = 0.0
    for test_id, duration in durations.items():
        if segments_for_test_file(test_id.split("::", 1)[0]):
            total += duration
    return total


def build_result(base_ref: str) -> dict[str, Any]:
    os.chdir(REPO_ROOT)
    changed_files = changed_files_from_git(base_ref)
    features_by_path = classify_tests()
    ast_selection = ast_select_tests(changed_files, features_by_path, base_ref)
    snob_selection = snob_select_tests(changed_files)

    snob_tests = [str(test) for test in snob_selection.get("tests", [])]
    combined_tests = _runnable_test_files(set(snob_tests) | set(ast_selection.tests))

    durations = load_durations()
    selected_seconds = estimate_duration(combined_tests, durations)
    baseline_seconds = narrowable_baseline_seconds(durations)
    seconds_by_suite = selected_seconds_by_suite(combined_tests, durations)
    return {
        "mode": "shadow",
        "base_ref": base_ref,
        "changed_files": changed_files,
        "changed_file_count": len(changed_files),
        "snob": snob_selection,
        "ast": asdict(ast_selection),
        "combined": {
            "tests": combined_tests,
            "count": len(combined_tests),
            # Product directories with a selected test file. ci-backend narrows the
            # product matrix to them on a legacy diff.
            "products": sorted({p for p in map(_product_name, combined_tests) if p}),
            "segments": selected_files_by_segment(combined_tests),
            "duration_seconds": round(selected_seconds),
        },
        "durations": {
            "snob_seconds": round(estimate_duration(snob_tests, durations)),
            "ast_seconds": round(estimate_duration(ast_selection.tests, durations)),
            "total_seconds": round(sum(durations.values())),
            # Draft-narrowable universe: the raw pytest execution seconds the selective run
            # spends vs. skips. Not CI minutes — the dashboard models overhead/concurrency.
            "narrowable_baseline_seconds": round(baseline_seconds),
            "selected_seconds": round(selected_seconds),
            "skipped_seconds": round(max(baseline_seconds - selected_seconds, 0.0)),
            "selected_seconds_by_segment": selected_seconds_by_segment(combined_tests, durations),
            "selected_django_seconds": seconds_by_suite["django"],
            "selected_product_seconds": seconds_by_suite["product"],
        },
    }


def format_summary(result: dict[str, Any]) -> str:
    snob = result["snob"]
    ast_data = result["ast"]
    combined = result["combined"]
    durations = result["durations"]

    lines = [
        "## Shadow test selection",
        "",
        "Shadow-only. Compares Snob's import-graph selection with PostHog-specific AST groups for API-client and other non-import-shaped tests.",
        "",
        "| Metric | Count | Est. duration |",
        "|---|---:|---:|",
        f"| Changed files | {result['changed_file_count']} | - |",
        f"| Snob-selected tests | {snob['count']} | {durations['snob_seconds']}s |",
        f"| AST-selected tests | {len(ast_data['tests'])} | {durations['ast_seconds']}s |",
        f"| Combined unique tests | {combined['count']} | {combined['duration_seconds']}s |",
        f"| Full duration data | - | {durations['total_seconds']}s |",
        f"| Narrowable baseline | - | {durations['narrowable_baseline_seconds']}s |",
        f"| Skipped (test exec) | - | {durations['skipped_seconds']}s |",
        "",
        "| AST group | Test files |",
        "|---|---:|",
    ]
    groups = ast_data.get("groups") or {}
    if groups:
        lines.extend(f"| `{name}` | {len(tests)} |" for name, tests in groups.items())
    else:
        lines.append("| none | 0 |")

    if snob.get("status") != "ok":
        lines += ["", f"**Snob error:** {snob.get('error', 'unknown')}"]

    full_run_reasons = ast_data.get("full_run_reasons") or []
    if full_run_reasons:
        lines += ["", "### Full-run signals", ""]
        lines.extend(f"- {reason}" for reason in full_run_reasons)

    return "\n".join(lines) + "\n"


def postmono_selector_answer(result: dict[str, Any], changed: list[str]) -> dict[str, Any]:
    """The selector's answer in PostMono's selector evidence format 1, without the revision stamps."""
    # turbo-discover.js runs the selector on a diff with no Python file too, and reads its answer there as it does
    # anywhere else. PostMono reads not_run as a trusted empty answer that sees every cascade, so the wrapper writes
    # it only when the selector gave exactly that. Missing durations keep any diff full even after a full pass, so
    # they write failed first. On a diff with no Python file, a failed Snob run writes failed too, since it keeps a
    # product cascade full after a full pass. A full-run request is an answer that turbo-discover.js waives after a
    # full pass, so it stays an ok answer with its full_run reasons. The selector can name tests without a
    # Python file in the diff, such as the sibling test of a changed snapshot, and that answer stays ok too.
    if not float(result.get("durations", {}).get("total_seconds") or 0) > 0:
        return {"format": 1, "status": "failed", "reason": "no test durations"}
    sees_cascades = result.get("snob", {}).get("status") == "ok"
    full_run = sorted(result.get("ast", {}).get("full_run_reasons", []))
    combined = result.get("combined", {})
    segments = combined.get("segments", {})
    names_tests = any(segments.values()) or bool(combined.get("products"))
    if not any(file.endswith(".py") for file in changed):
        if not sees_cascades:
            return {"format": 1, "status": "failed", "reason": "Snob failed"}
        if not full_run and not names_tests:
            return {"format": 1, "status": "not_run", "reason": "no Python file in the diff"}
    return {
        "format": 1,
        "status": "ok",
        "reason": "",
        "full_run": full_run,
        "sees_cascades": sees_cascades,
        "subset": {variant: sorted(segments[variant]) for variant in POSTMONO_VARIANTS if segments.get(variant)},
        "units": sorted(combined.get("products", [])),
        # Temporal-segment and no-segment files such as posthog/dags/tests sit in no subset, so a rule that needs
        # every selected file reads this list.
        "tests": sorted(combined.get("tests", [])),
    }


def postmono_evidence_writer(base: str, head: str) -> Any:
    # The envelope lives in PostMono's PostHog adapter, a standalone uv project. Its module uses the standard library
    # only, so a path entry is enough to share it with this script's environment.
    sys.path.insert(0, str(POSTMONO_ADAPTER))
    from postmono_posthog.evidence_file import StampedEvidenceWriter

    return StampedEvidenceWriter(base, head)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", required=True, help="Base ref for git diff, for example origin/master")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON")
    parser.add_argument(
        "--summary-path",
        help="Append a Markdown summary to this file (e.g. $GITHUB_STEP_SUMMARY)",
    )
    parser.add_argument("--postmono-out", type=Path, help="Write PostMono's selector evidence to this file")
    parser.add_argument("--postmono-base", help="The full SHA of the diff's base, stamped into --postmono-out")
    parser.add_argument("--postmono-head", help="The full SHA of the checked-out head, stamped into --postmono-out")
    args = parser.parse_args()

    writer = None
    if args.postmono_out is not None:
        if not args.postmono_base or not args.postmono_head:
            parser.error("--postmono-out needs --postmono-base and --postmono-head")
        # Built before the selection runs, so a bad stamp fails fast and writes nothing.
        writer = postmono_evidence_writer(args.postmono_base, args.postmono_head)

    try:
        result = build_result(args.base_ref)
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(f"Error: git diff against {args.base_ref!r} failed: {exc.stderr}\n")
        sys.exit(1)

    indent = 2 if args.pretty else None
    sys.stdout.write(json.dumps(result, indent=indent, sort_keys=True) + "\n")

    if args.summary_path:
        with Path(args.summary_path).expanduser().open("a") as fh:
            fh.write(format_summary(result))

    if writer is not None:
        writer.write(args.postmono_out, postmono_selector_answer(result, result["changed_files"]))


if __name__ == "__main__":
    main()
