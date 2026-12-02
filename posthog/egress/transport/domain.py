"""Declarative egress domains: one :class:`EgressDomain` per third-party API, and the shared client
built from it.

A domain package holds the vendor facts in an ``EgressDomain`` and wraps it in one
:class:`EgressDomainClient`. The client draws on the declared budget, records on the shared
``egress_api_*`` metric family, and parses the declared headers, so the package writes no client
subclass, limiter gate or metric code. See "Adding a new egress domain" in the egress README.
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType

import requests

from posthog.dataclasses import frozen
from posthog.egress.limiter.outbound import get_outbound_rate_limiter
from posthog.egress.limiter.policies import PolicyProvider, Priority, register_policy
from posthog.egress.observability.observability import (
    EgressMetrics,
    EgressObservability,
    ResponseParser,
    shared_egress_metrics,
)
from posthog.egress.transport.transport import EgressBudgetExhausted, EgressClient


@frozen
class EgressBudget:
    """The shared budget of a gated domain.

    ``policy`` comes from ``per_minute_and_hourly_policy`` or ``per_minute_and_window_policy``, so the
    counts are read from named settings. ``owner_kind`` is the middle segment of the limiter key
    ``{domain}:{owner_kind}:{scope}``, such as ``account``. ``default_priority`` is the lane a call
    gets when its caller passes none, and it is never ``CRITICAL``.
    """

    policy: PolicyProvider
    owner_kind: str
    default_priority: Priority

    def __post_init__(self) -> None:
        # A caller that passes no lane gets this one, and a CRITICAL call is never shed, so a CRITICAL
        # default would make the budget advisory for every caller that forgets to pick a lane.
        if self.default_priority is Priority.CRITICAL:
            raise ValueError("EgressBudget.default_priority must be a sheddable lane, not CRITICAL")


@frozen
class EgressDomain:
    """The facts about one third-party API that the shared client needs.

    ``name`` equals the domain's package directory under ``posthog/egress/``. ``budget`` is ``None``
    for a record-only domain, which records every call and gates none.

    ``endpoint_normalizer`` has no default, so every domain decides how a URL becomes an endpoint
    label. ``default_normalize_endpoint`` templates out numeric ids only, and a path that carries
    another id, such as a slug or a hash, needs its own normalizer.

    ``fixed_scope`` is the budget owner for a domain whose whole instance shares one account, such as
    ``"default"``. Without it the caller passes ``scope``, and a call without a scope is not gated and
    records no gauges. A record-only domain that sends a customer's token passes no scope, so that
    each customer does not add a metric series.

    ``header_parser`` reads the rate-limit headers the vendor documents. Leave it out when the vendor
    documents none.

    ``legacy_metrics`` keeps the metric names of a domain that shipped before the shared family. A new
    domain leaves it out and records on ``egress_api_*``.
    """

    name: str
    budget: EgressBudget | None
    endpoint_normalizer: Callable[[str | None], str]
    fixed_scope: str | None = None
    header_parser: ResponseParser | None = None
    standard_headers: Mapping[str, str] = MappingProxyType({})
    legacy_metrics: EgressMetrics | None = None


class EgressDomainClient(EgressClient):
    """The client for a declared domain. Construct one per domain, at import of the domain module.

    Construction registers the domain's policy, so the limiter can resolve the domain's keys from
    the first call on. Auth stays with the caller, who passes it in ``headers`` or in the request
    body, so the client holds no credential.
    """

    def __init__(self, domain: EgressDomain) -> None:
        self.domain = domain
        self.egress_domain = domain.name
        self.observability = EgressObservability(
            domain.legacy_metrics or shared_egress_metrics(domain.name),
            parser=domain.header_parser,
            endpoint_normalizer=domain.endpoint_normalizer,
        )
        if domain.budget is not None:
            register_policy(domain.name, domain.budget.policy)

    def limiter_key(self, scope: str) -> str:
        """The limiter key of ``scope``'s budget, for a caller that paces with ``pace_seconds``."""
        if self.domain.budget is None:
            raise ValueError(f"egress domain {self.domain.name} is record-only and has no limiter key")
        return f"{self.domain.name}:{self.domain.budget.owner_kind}:{scope}"

    def _default_priority(self) -> Priority:
        if self.domain.budget is None:
            # Nothing is gated, so the lane only labels the span. Keep the label RecordedEgressClient gives.
            return Priority.CRITICAL
        return self.domain.budget.default_priority

    def request(
        self,
        method: str,
        url: str,
        *,
        source: str,
        headers: dict[str, str] | None = None,
        scope: str | None = None,
        priority: Priority | None = None,
        endpoint: str | None = None,
        timeout: float | tuple[float, float] | None = None,
        session: requests.Session | None = None,
        **kwargs: object,
    ) -> requests.Response:
        """Make a recorded request, gated when the domain declares a budget. ``priority`` defaults to
        the domain's declared lane. A denied sheddable call raises :class:`EgressBudgetExhausted`."""
        if scope is not None and self.domain.fixed_scope is not None:
            raise ValueError(f"egress domain {self.domain.name} has the fixed scope {self.domain.fixed_scope!r}")
        return super().request(
            method,
            url,
            source=source,
            headers=headers,
            scope=self.domain.fixed_scope if scope is None else scope,
            priority=self._default_priority() if priority is None else priority,
            endpoint=endpoint,
            timeout=timeout,
            session=session,
            **kwargs,
        )

    def _standard_headers(self) -> dict[str, str]:
        return dict(self.domain.standard_headers)

    def _before_request(self, scope: str | None, source: str, priority: Priority, url: str) -> None:
        if self.domain.budget is None:
            return
        self._gate(scope, source, priority, url)

    def _consume(self, scope: str, priority: Priority, source: str, url: str) -> bool:
        return get_outbound_rate_limiter().consume_sync(self.limiter_key(scope), priority=priority, source=source)

    def _budget_exhausted_error(self, scope: str) -> EgressBudgetExhausted:
        return EgressBudgetExhausted(f"{self.domain.name} egress budget exhausted", scope=scope)
