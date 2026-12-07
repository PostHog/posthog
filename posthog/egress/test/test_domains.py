import re
import ast
import asyncio
import importlib
from collections.abc import Callable
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

import yaml
import requests
import responses
from prometheus_client import Counter, Gauge

import posthog.egress
from posthog.egress.firecrawl.transport import firecrawl_request
from posthog.egress.google_workspace.transport import (
    GoogleWorkspaceApi,
    GoogleWorkspaceClient,
    google_workspace_request,
)
from posthog.egress.harmonic.transport import harmonic_request
from posthog.egress.limiter.policies import Priority, resolve_policy
from posthog.egress.logodev.transport import LogoDevHost, logodev_request
from posthog.egress.observability.observability import EgressMetrics
from posthog.egress.openai_auth.transport import openai_auth_request
from posthog.egress.pwned_passwords.transport import pwned_passwords_request
from posthog.egress.slack.transport import slack_request
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressRedirectRefused, api_url
from posthog.egress.typesafe.transport import typesafe_request
from posthog.egress.vercel.transport import vercel_request
from posthog.rate_budgets.policies import _REGISTRY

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


def _calls_to(domain: Path, function_name: str) -> list[ast.Call]:
    return [
        node
        for tree in _domain_trees(domain)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == function_name
    ]


def _shared_metrics_calls(domain: Path) -> list[ast.Call]:
    return _calls_to(domain, "shared_egress_metrics")


def _recorded_domain_name(call: ast.Call) -> str | None:
    name: ast.expr | None
    if call.args:
        name = call.args[0]
    else:
        name = next((keyword.value for keyword in call.keywords if keyword.arg == "domain"), None)
    if isinstance(name, ast.Constant) and isinstance(name.value, str):
        return name.value
    return None


def test_every_domain_on_the_shared_family_records_under_its_directory_name() -> None:
    misnamed = [
        domain.name
        for domain in _domain_dirs()
        for call in _shared_metrics_calls(domain)
        if _recorded_domain_name(call) != domain.name
    ]
    assert misnamed == []


# These domains shipped with their own metric names, and dashboards query those names, so they stay.
# The set only shrinks: a new domain records on the shared family, and a domain that moves there
# leaves the set.
_OWN_METRIC_DOMAINS = frozenset(
    {
        "browserless",
        "firecrawl",
        "github",
        "gitlab",
        "google_workspace",
        "harmonic",
        "logodev",
        "openai_auth",
        "pwned_passwords",
        "slack",
        "typesafe",
        "vercel",
        "workos_radar",
    }
)


def test_new_domains_record_on_the_shared_family() -> None:
    domains = _domain_dirs()
    declares_own_metrics = {domain.name for domain in domains if _calls_to(domain, "EgressMetrics")}
    new_domains_with_own_metrics = sorted(declares_own_metrics - _OWN_METRIC_DOMAINS)
    new_domains_off_the_family = [
        domain.name
        for domain in domains
        if domain.name not in _OWN_METRIC_DOMAINS and not _shared_metrics_calls(domain)
    ]
    assert new_domains_with_own_metrics == []
    assert new_domains_off_the_family == []


def _passes_endpoint_normalizer(call: ast.Call) -> bool:
    return len(call.args) >= 3 or any(keyword.arg == "endpoint_normalizer" for keyword in call.keywords)


# On the shared family a raw-URL endpoint label with a customer slug mints series that every domain's
# queries pay for, and the default normalizer only templates numeric ids. Passing the normalizer by
# name makes a new domain decide, even when the decision is the default.
def test_shared_family_domains_pass_an_endpoint_normalizer() -> None:
    implicit = [
        domain.name
        for domain in _domain_dirs()
        if _shared_metrics_calls(domain)
        for call in _calls_to(domain, "EgressObservability")
        if not _passes_endpoint_normalizer(call)
    ]
    assert implicit == []


def test_own_metric_domains_still_declare_their_own_metrics() -> None:
    declares_own_metrics = {domain.name for domain in _domain_dirs() if _calls_to(domain, "EgressMetrics")}
    assert sorted(_OWN_METRIC_DOMAINS - declares_own_metrics) == []


def _module_string_constants(tree: ast.Module) -> dict[str, str]:
    constants = {}
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
        else:
            continue
        if isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
            for target in targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = statement.value.value
    return constants


def _registered_policy_names(domain: Path) -> list[str]:
    names = []
    for tree in _domain_trees(domain):
        constants = _module_string_constants(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "register_policy"
            ):
                continue
            name = node.args[0] if node.args else next(kw.value for kw in node.keywords if kw.arg == "domain")
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                names.append(name.value)
            elif isinstance(name, ast.Name) and name.id in constants:
                names.append(constants[name.id])
            else:
                names.append(ast.unparse(name))
    return names


_HOST_RULE = _EGRESS_ROOT.parents[1] / ".semgrep/rules/devex/vendor-api-hosts-go-through-egress.yaml"

# GitHub joins the host rule once github_request takes a path, because its callers still write full
# URLs. GitLab and Browserless call a host that the customer or the operator configures.
_DOMAINS_OUTSIDE_THE_HOST_RULE = {"github", "gitlab", "browserless"}


def _host_rule_regex() -> re.Pattern[str]:
    rule = yaml.safe_load(_HOST_RULE.read_text())["rules"][0]
    regex = next(item["metavariable-regex"]["regex"] for item in rule["patterns"] if "metavariable-regex" in item)
    return re.compile(regex)


def _host_constants(domain: Path) -> dict[str, str]:
    hosts = {}
    for module_name in ("transport.py", "client.py"):
        module = domain / module_name
        if not module.is_file():
            continue
        constants = _module_string_constants(ast.parse(module.read_text()))
        hosts.update({name: value for name, value in constants.items() if value.startswith("https://")})
    return hosts


def test_every_domain_host_is_private_and_in_the_vendor_host_rule() -> None:
    regex = _host_rule_regex()
    domains = [domain for domain in _domain_dirs() if domain.name not in _DOMAINS_OUTSIDE_THE_HOST_RULE]
    uncovered = [
        f"{domain.name}: {host}"
        for domain in domains
        for host in _host_constants(domain).values()
        if not regex.match(host)
    ]
    # A caller that imports a public host constant can send a raw call that the rule cannot see.
    exported = [
        f"{domain.name}.{name}" for domain in domains for name in _host_constants(domain) if not name.startswith("_")
    ]
    # A domain that builds its host some other way would skip both checks above without a sound.
    hostless = [domain.name for domain in domains if not _host_constants(domain)]
    assert uncovered == []
    assert exported == []
    assert hostless == []


def test_every_registered_policy_name_matches_its_domain_directory() -> None:
    misnamed = [
        f"{domain.name}: {name}"
        for domain in _domain_dirs()
        for name in _registered_policy_names(domain)
        if name != domain.name and not name.startswith(f"{domain.name}_")
    ]
    assert misnamed == []


# register_policy replaces a provider registered under the same name, so a package named after another
# domain's resource policy (a `github_search` directory) would silently swap that domain's budget.
def test_every_registered_policy_name_has_one_owning_domain() -> None:
    owners: dict[str, set[str]] = {}
    for domain in _domain_dirs():
        for name in _registered_policy_names(domain):
            owners.setdefault(name, set()).add(domain.name)
    shared = {name: sorted(domains) for name, domains in owners.items() if len(domains) > 1}
    assert shared == {}


# A gated client refuses a call with no scope, so a helper that drops `scope=` fails any test that
# calls it. Every caller test mocks google_workspace_request away, so this is the one test that does.
def test_google_workspace_request_sheds_a_call_when_its_budget_is_spent() -> None:
    with (
        patch.object(GoogleWorkspaceClient, "_consume", return_value=False),
        patch("requests.request") as upstream,
        pytest.raises(EgressBudgetExhausted),
    ):
        google_workspace_request(
            "GET",
            "/v3/users/me/calendarList",
            api=GoogleWorkspaceApi.CALENDAR,
            access_token="token",
            account_id="account-1",
            source="test",
            endpoint="calendarList",
        )

    upstream.assert_not_called()


_ATTACKER_URL = "https://attacker.example.com/collect"

# Each sync helper that takes a path, with the method it sends and the vendor base it joins the path to.
_SYNC_PATH_HELPERS = [
    pytest.param(
        lambda path: slack_request("POST", path, source="test", endpoint="x"),
        "POST",
        "https://slack.com/api",
        id="slack",
    ),
    pytest.param(
        lambda path: vercel_request("GET", path, source="test", installation_id=None),
        "GET",
        "https://api.vercel.com",
        id="vercel",
    ),
    pytest.param(
        lambda path: logodev_request("GET", path, host=LogoDevHost.API, source="test"),
        "GET",
        "https://api.logo.dev",
        id="logodev_api",
    ),
    pytest.param(
        lambda path: logodev_request("GET", path, host=LogoDevHost.IMG, source="test"),
        "GET",
        "https://img.logo.dev",
        id="logodev_img",
    ),
    pytest.param(
        lambda path: google_workspace_request(
            "GET",
            path,
            api=GoogleWorkspaceApi.GMAIL,
            access_token="token",
            account_id="account-1",
            source="test",
            endpoint="x",
        ),
        "GET",
        "https://gmail.googleapis.com/gmail",
        id="google_workspace",
    ),
    pytest.param(
        lambda path: openai_auth_request("POST", path, source="test", endpoint="x"),
        "POST",
        "https://auth.openai.com/oauth",
        id="openai_auth",
    ),
    pytest.param(
        lambda path: pwned_passwords_request(path, source="test"),
        "GET",
        "https://api.pwnedpasswords.com",
        id="pwned_passwords",
    ),
    pytest.param(
        lambda path: firecrawl_request("POST", path, api_key="key", source="test", endpoint="x"),
        "POST",
        "https://api.firecrawl.dev",
        id="firecrawl",
    ),
    pytest.param(
        lambda path: typesafe_request("POST", path, api_key="key", source="test", endpoint="x"),
        "POST",
        "https://api.typesafe.ai",
        id="typesafe",
    ),
]


def _send_harmonic(path: str) -> object:
    return asyncio.run(harmonic_request(MagicMock(), "POST", path, source="test"))


@pytest.mark.parametrize(
    "send",
    [pytest.param(case.values[0], id=case.id) for case in _SYNC_PATH_HELPERS]
    + [pytest.param(_send_harmonic, id="harmonic")],
)
@pytest.mark.parametrize(
    "path",
    [
        _ATTACKER_URL,
        "collect",
        "/../x",
        "/%2%65%2%65/x",
        "/v1/./x",
        "/x/..%2fadmin",
        "/x/..;/y",
        "//evil.example.com/x",
        "/x#fragment",
    ],
)
def test_domain_helpers_refuse_a_path_that_is_not_an_api_path(send: Callable[[str], object], path: str) -> None:
    with patch("requests.request") as upstream, pytest.raises(ValueError):
        send(path)

    upstream.assert_not_called()


def test_api_url_percent_encodes_a_name_with_spaces() -> None:
    # Repo files and branch names reach these paths, and requests used to encode them on its own.
    assert api_url("https://api.example.com", "/v1/a b\nc?q=x y") == "https://api.example.com/v1/a%20b%0Ac?q=x%20y"


@pytest.mark.parametrize("send, method, base_url", _SYNC_PATH_HELPERS)
@pytest.mark.parametrize("headers", [{"Location": _ATTACKER_URL}, {}], ids=["with_location", "without_location"])
def test_domain_helpers_refuse_a_redirect_instead_of_following_it(
    send: Callable[[str], requests.Response], method: str, base_url: str, headers: dict[str, str]
) -> None:
    with responses.RequestsMock() as vendor:
        vendor.add(method, f"{base_url}/x", status=302, headers=headers)
        with pytest.raises(EgressRedirectRefused) as refused:
            send("/x")

        assert [call.request.url for call in vendor.calls] == [f"{base_url}/x"]
    assert _ATTACKER_URL not in str(refused.value)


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
