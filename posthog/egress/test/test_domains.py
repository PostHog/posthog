import ast
import ast
import importlib
from collections.abc import Callable
from pathlib import Path

import pytest
from unittest.mock import patch

from prometheus_client import Counter, Gauge

import posthog.egress
from posthog.egress.google_workspace.transport import GoogleWorkspaceClient, google_workspace_request
from posthog.egress.limiter.policies import _REGISTRY, Priority, resolve_policy
from posthog.egress.observability.observability import EgressMetrics
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient
from posthog.egress.workos_radar.transport import WorkosRadarReportClient, workos_radar_report

_EGRESS_ROOT = Path(posthog.egress.__file__).parent

# Packages under posthog/egress/ that every domain shares. Any other package is a domain, so a new
# shared package goes here or the domain checks below fail it for having no README.
_SHARED_PACKAGES = {"limiter", "observability", "transport", "test"}

_FLAT_DOMAINS = {"google_workspace", "workos_radar"}

_CLIENT_BASES = {"EgressClient", "RecordedEgressClient", "AsyncEgressClient"}


def _domain_dirs() -> list[Path]:
    return sorted(
        path
        for path in _EGRESS_ROOT.iterdir()
        if (path / "__init__.py").is_file() and path.name not in _SHARED_PACKAGES
    )


# The domain checks read source instead of importing each module, because an import built from a
# directory name is an import Hoglint cannot follow.
def _domain_trees(domain: Path) -> list[ast.Module]:
    return [ast.parse(path.read_text()) for path in sorted(domain.glob("*.py"))]


def _base_names(node: ast.ClassDef) -> set[str]:
    names = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def _client_classes(trees: list[ast.Module]) -> list[ast.ClassDef]:
    classes = [node for tree in trees for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    client_names = set(_CLIENT_BASES)
    clients: list[ast.ClassDef] = []
    found_more = True
    while found_more:
        found_more = False
        for node in classes:
            if node.name in client_names or not _base_names(node) & client_names:
                continue
            client_names.add(node.name)
            clients.append(node)
            found_more = True
    return clients


def _declared_egress_domain(node: ast.ClassDef) -> str | None:
    for statement in node.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if not any(isinstance(target, ast.Name) and target.id == "egress_domain" for target in targets):
            continue
        if isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            return statement.value.value
    return None


def _defaults_to_critical(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    arguments = function.args
    positional = arguments.posonlyargs + arguments.args
    pairs = list(zip(positional[len(positional) - len(arguments.defaults) :], arguments.defaults))
    pairs += [(arg, default) for arg, default in zip(arguments.kwonlyargs, arguments.kw_defaults) if default]
    for arg, default in pairs:
        if arg.arg != "priority":
            continue
        return isinstance(default, ast.Attribute) and default.attr == "CRITICAL"
    return False


def _cites_sources(readme: Path) -> bool:
    if not readme.is_file():
        return False
    _, _, sources = readme.read_text().partition("\n## Sources\n")
    return "https://" in sources


def test_every_domain_documents_itself_in_a_readme_with_sources() -> None:
    missing = [domain.name for domain in _domain_dirs() if not _cites_sources(domain / "README.md")]
    assert missing == []


def test_every_domain_client_names_its_domain_on_spans() -> None:
    mislabeled = [
        f"{domain.name}.{client.name}"
        for domain in _domain_dirs()
        for client in _client_classes(_domain_trees(domain))
        if _declared_egress_domain(client) != domain.name
    ]
    assert mislabeled == []


def test_no_domain_request_helper_defaults_to_the_never_shed_lane() -> None:
    critical_defaults = [
        f"{domain.name}.{node.name}"
        for domain in _domain_dirs()
        for tree in _domain_trees(domain)
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name == f"{domain.name}_request"
        and _defaults_to_critical(node)
    ]
    assert critical_defaults == []


def test_only_reviewed_domains_run_a_flat_policy() -> None:
    domain_names = {domain.name for domain in _domain_dirs()}
    for domain in _domain_dirs():
        if (domain / "limiter.py").is_file():
            importlib.import_module(f"posthog.egress.{domain.name}.limiter")

    # A domain registers under its directory name or a `<name>_` prefix (GitHub's search meters), which
    # leaves out the flat policies that modules outside egress register in the same test run.
    flat = {
        name
        for name in _REGISTRY
        if any(name == domain or name.startswith(f"{domain}_") for domain in domain_names)
        and resolve_policy(f"{name}:scope:1").reserve_fraction(Priority.BATCH) == 0.0
    }
    assert flat == _FLAT_DOMAINS


def _egress_domain_calls(domain: Path) -> Iterator[ast.Call]:
    # Parsed rather than imported, so the check needs no import with a computed module name.
    for source in sorted(domain.glob("*.py")):
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "EgressDomain":
                yield node


def test_every_declared_domain_is_named_after_its_directory() -> None:
    misnamed = []
    for domain in _domain_dirs():
        for call in _egress_domain_calls(domain):
            name = next((keyword.value for keyword in call.keywords if keyword.arg == "name"), None)
            if not (isinstance(name, ast.Constant) and name.value == domain.name):
                misnamed.append(domain.name)
    assert misnamed == []


def test_only_reviewed_declared_domains_override_the_reserve() -> None:
    # Any `reserve=` counts, because a custom ladder needs the same review as a flat one.
    overriding = {
        domain.name
        for domain in _domain_dirs()
        for call in _egress_domain_calls(domain)
        if any(isinstance(node, ast.keyword) and node.arg == "reserve" for node in ast.walk(call))
    }
    assert overriding <= _FLAT_DOMAINS


# The helpers that pass their own scope and that no other test proves to reach the gate. Dropping the
# scope argument from one of them leaves every call ungated, because the base client treats a missing
# scope as an identity-blind caller.
@pytest.mark.parametrize(
    "client_class, call_helper",
    [
        pytest.param(
            GoogleWorkspaceClient,
            lambda: google_workspace_request(
                "GET",
                "https://www.googleapis.com/calendar/v3/users/me/calendarList",
                access_token="token",
                account_id="account-1",
                source="test",
                endpoint="calendarList",
            ),
            id="google_workspace",
        ),
        pytest.param(
            WorkosRadarReportClient,
            lambda: workos_radar_report(
                "https://api.workos.com/radar/attempts/1", api_key="key", timeout=1, json={"action": "login"}
            ),
            id="workos_radar",
        ),
    ],
)
def test_gated_helper_sheds_a_call_when_its_budget_is_spent(
    client_class: type[EgressClient], call_helper: Callable[[], object]
) -> None:
    with (
        patch.object(client_class, "_consume", return_value=False),
        patch("requests.request") as upstream,
        pytest.raises(EgressBudgetExhausted),
    ):
        call_helper()

    upstream.assert_not_called()


@pytest.mark.parametrize(
    "counter_labels, gauge_labels",
    [
        pytest.param(["scope", "endpoint", "method", "status_code", "source"], None, id="counter_out_of_order"),
        pytest.param(["scope", "method", "endpoint", "status_code"], None, id="counter_without_source"),
        pytest.param(
            ["scope", "method", "endpoint", "status_code", "source"], ["resource", "scope"], id="gauge_swapped"
        ),
        pytest.param(
            ["account", "method", "endpoint", "status_code", "source"], ["scope", "resource"], id="gauge_scope_differs"
        ),
    ],
)
def test_metrics_refuse_labels_the_recorder_would_fill_out_of_order(
    counter_labels: list[str], gauge_labels: list[str] | None
) -> None:
    counter = Counter("egress_test_requests", "", labelnames=counter_labels, registry=None)
    gauge = Gauge("egress_test_remaining", "", labelnames=gauge_labels, registry=None) if gauge_labels else None

    with pytest.raises(ValueError):
        EgressMetrics(request_counter=counter, remaining_gauge=gauge)
