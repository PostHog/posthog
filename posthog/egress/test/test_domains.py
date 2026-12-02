import inspect
import pkgutil
import importlib
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
from unittest.mock import patch

from prometheus_client import Counter, Gauge

import posthog.egress
from posthog.egress.google_workspace.transport import GoogleWorkspaceClient, google_workspace_request
from posthog.egress.limiter.policies import _REGISTRY, Priority, resolve_policy
from posthog.egress.observability.observability import EgressMetrics
from posthog.egress.transport.transport import (
    AsyncEgressClient,
    EgressBudgetExhausted,
    EgressClient,
    RecordedEgressClient,
)
from posthog.egress.workos_radar.transport import WorkosRadarReportClient, workos_radar_report

_EGRESS_ROOT = Path(posthog.egress.__file__).parent

# Packages under posthog/egress/ that every domain shares. Any other package is a domain, so a new
# shared package goes here or the domain checks below fail it for having no README.
_SHARED_PACKAGES = {"limiter", "observability", "transport", "test"}

_FLAT_DOMAINS = {"google_workspace", "workos_radar"}


def _domain_dirs() -> list[Path]:
    return sorted(
        path
        for path in _EGRESS_ROOT.iterdir()
        if (path / "__init__.py").is_file() and path.name not in _SHARED_PACKAGES
    )


def _domain_modules(domain: Path) -> Iterator[ModuleType]:
    for module_info in pkgutil.iter_modules([str(domain)]):
        yield importlib.import_module(f"posthog.egress.{domain.name}.{module_info.name}")


def _cites_sources(readme: Path) -> bool:
    if not readme.is_file():
        return False
    _, _, sources = readme.read_text().partition("\n## Sources\n")
    return "https://" in sources


def test_every_domain_documents_itself_in_a_readme_with_sources() -> None:
    missing = [domain.name for domain in _domain_dirs() if not _cites_sources(domain / "README.md")]
    assert missing == []


def test_every_domain_client_names_its_domain_on_spans() -> None:
    mislabeled = []
    for domain in _domain_dirs():
        for module in _domain_modules(domain):
            for name, cls in inspect.getmembers(module, inspect.isclass):
                if cls.__module__ != module.__name__ or not issubclass(cls, (RecordedEgressClient, AsyncEgressClient)):
                    continue
                if vars(cls).get("egress_domain") != domain.name:
                    mislabeled.append(name)
    assert mislabeled == []


def test_no_domain_request_helper_defaults_to_the_never_shed_lane() -> None:
    critical_defaults = []
    for domain in _domain_dirs():
        for module in _domain_modules(domain):
            helper = vars(module).get(f"{domain.name}_request")
            if helper is None:
                continue
            priority = inspect.signature(helper).parameters.get("priority")
            if priority is not None and priority.default is Priority.CRITICAL:
                critical_defaults.append(f"{module.__name__}.{helper.__name__}")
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
