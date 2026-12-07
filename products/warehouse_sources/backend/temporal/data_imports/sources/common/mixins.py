import re
import time
import random
import socket
import ipaddress
import dataclasses
from collections.abc import Callable, Generator, Sequence
from contextlib import ExitStack, _GeneratorContextManager, contextmanager
from typing import Any, Generic, Protocol, TypeVar

from django.conf import settings
from django.db import OperationalError, close_old_connections

import paramiko
import structlog
from sshtunnel import BaseSSHTunnelForwarderError, SSHTunnelForwarder
from temporalio import activity

from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.integrations import AuthType, IntegrationManager, IntegrationNotFound, IntegrationRecord
from posthog.psycopg_helpers import (
    is_resolvable_hostname,
    is_temporary_resolution_failure,
    prefer_routable_addresses,
    resolve_psycopg_hostaddr_with_timeout,
)
from posthog.security.oob_domains import OOB_DOMAIN_REFUSAL, matched_oob_domain
from posthog.temporal.common.errors import NonReportableError
from posthog.utils import get_instance_region

from products.warehouse_sources.backend.models.ssh_tunnel import SSHTunnel
from products.warehouse_sources.backend.models.util import _is_safe_public_ip
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.deadline import (
    DeadlineExceededError,
    run_with_deadline,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.gateway_context import (
    current_gateway_context,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)

logger = structlog.get_logger(__name__)

_INTERNAL_IP_ERROR = (
    "This host points to an internal or private IP address, which PostHog can't reach. "
    "Use a host that's reachable from the public internet."
)
_DNS_FAILURE_ERROR = "Host could not be resolved"
# A name with no dot, such as a Docker Compose service name, only resolves inside the network that
# defines it, so "check the spelling" sends the customer the wrong way. Sources match the "Couldn't
# resolve the host" prefix to stop retrying a broken sync, so keep it.
_SHORT_HOST_NAME_ERROR = (
    "Couldn't resolve the host because it's a short name that only works inside your own network. "
    "Enter the full public hostname or IP address instead."
)
_MALFORMED_HOST_ERROR = (
    "Enter a single hostname or IP address for the host, without a port, path, comma, space or trailing dot."
)
_NON_ASCII_HOST_ERROR = (
    "This host has characters outside ASCII. Enter its punycode form instead, the spelling that starts with xn--."
)

# The longest the host check waits for a DNS answer before it reports a temporary failure.
HOST_RESOLUTION_TIMEOUT_SECONDS = 15

# The sync registry and the schema-refresh map match this prefix; the rest of the message carries
# the volatile host details.
DATABASE_HOST_NOT_ALLOWED_ERROR = "Database host not allowed"
SSH_TUNNEL_HOST_NOT_ALLOWED_ERROR = "SSH tunnel host not allowed"
SOURCE_HOST_NOT_ALLOWED_ERROR = "Source host not allowed"
TEMPORARY_HOST_RESOLUTION_PREFIX = "Temporary failure resolving the host"
# Stored as the job's error once every retry of a connect was spent on the pin's own lookup failing.
HOST_RESOLUTION_EXHAUSTED_MESSAGE = (
    "PostHog could not resolve your database host: the DNS lookup timed out or the resolver asked "
    "to try again on every attempt. Check that the host name is correct and that its DNS records "
    "are answering. This sync is still enabled and will run again on its next schedule."
)
DATABASE_HOST_NOT_ALLOWED_GUIDANCE = (
    "PostHog rejected this source's database host because it either couldn't be resolved, or "
    "resolves to a private/internal address. Check the host is spelled correctly and reachable "
    "from the public internet, then re-enable the sync."
)


class TemporaryHostResolutionError(NonReportableError):
    """The resolver failed while the policy looked a host up, without answering about the name.

    Not a policy decision, so no non-retryable registry matches its message and the CDC classifier
    leaves it unknown: the work fails and is retried. `NonReportableError` keeps every retry of a
    resolver outage out of error tracking, on the activities that do not classify it themselves.
    """

    def __init__(self, host: str) -> None:
        super().__init__(f"{TEMPORARY_HOST_RESOLUTION_PREFIX} '{host}'. Try again in a moment.")


class HostNotAllowedError(NonReportableError):
    """A direct database or SSH tunnel host resolved to an address PostHog won't connect to.

    Raised at connect time by `_check_direct_host`, `_pinned_ssh_host`, `pinned_connect_host` and
    `pinned_host_kwargs`. A host can pass the validation-layer check and still land here, because
    each check resolves the host again and a short-TTL record can answer public for one lookup and
    private for the next. It is always the customer's own DNS or network config, never a PostHog
    defect, and retrying re-hits the same rejection, so it must fail the work without minting an
    error tracking issue.

    Two connect paths reach it, and each suppresses reporting its own way:
    - Import pipeline (Temporal): `NonReportableError` makes the activity interceptor fail the
      activity without capturing. The message is unchanged so `Any_Source_Errors` still matches it
      and pauses the schema.
    - Direct query (HogQL): the direct-source adapter catches this and re-raises `ExposedHogQLError`
      so the query runner returns a 4xx instead of capturing a platform failure.
    """


def is_team_allowlisted_for_internal_hosts(team_id: int) -> bool:
    """Whether this team may point warehouse sources at PostHog-internal hosts.

    Only our own internal analytics projects: team 2 in US, team 1 in EU.
    Gates both the SSRF host check and the egress-proxy bypass for direct
    connections to internal databases.
    """
    region = get_instance_region()
    return (region == "US" and team_id == 2) or (region == "EU" and team_id == 1)


@dataclasses.dataclass(frozen=True, kw_only=True)
class HostResolution:
    """The outcome of `resolve_safe_host` or `check_resolved_addresses`.

    `connect_host` is None exactly when the host was rejected, in which case `error` carries
    the user-facing reason.

    `addresses` holds every address the caller may dial, in resolver order. When the check ran,
    each one passed it. When the check was skipped, they are whatever the caller resolved, which
    is nothing for `resolve_safe_host` because it does not look the host up in that case.
    """

    connect_host: str | None
    error: str | None
    addresses: tuple[str, ...] = ()


def _is_host_safe(
    host: str, team_id: int, *, port: int | None = None, source_type: str | None = None
) -> tuple[bool, str | None]:
    """Whether a host is safe to connect to. See `resolve_safe_host` for the policy.

    `port` and `source_type` narrow the managed-warehouse exemption to the listener that source
    type is served on. A caller that omits them still gets a safe answer: the exemption is then
    unavailable, which is the refusal direction.

    Callers that go on to open the connection themselves should use `resolve_safe_host` and
    connect to the address it returns, so that the address checked is the address used.
    """
    try:
        resolution = resolve_safe_host(host, team_id, port=port, source_type=source_type)
    except TemporaryHostResolutionError as e:
        return False, str(e)
    return resolution.connect_host is not None, resolution.error


def resolve_safe_host(
    host: str, team_id: int | None, *, port: int | None = None, source_type: str | None = None
) -> HostResolution:
    """Resolve a host to the address a connection should actually be made to.

    Only enforced on cloud deployments — self-hosted instances are allowed
    to connect to any host.

    Resolves hostnames via DNS and requires every resolved IP to be globally routable per
    _is_safe_public_ip, which blocks private, loopback, link-local, multicast, reserved,
    shared address space (CGNAT), and their IPv6-mapped forms.

    team whitelist: team_id 2 in US, team_id 1 in EU are allowed
    to use internal IPs.

    When the check applies, `connect_host` is one of the validated IPs rather than the
    hostname that was passed in, and callers must connect to it. Handing the hostname to a
    connection library resolves it a second time, and a record with a short TTL can answer
    with a public address for this check and a private one for the connect, which defeats the
    check entirely. When the check is skipped there is no resolution to pin, so the hostname
    comes back unchanged.

    A client that cannot dial a bare address, because it needs the name for SNI or dials several
    addresses in turn, resolves the host itself and passes the answer to
    `check_resolved_addresses` instead, so the set it validates is the set it dials.

    A managed-warehouse host is resolved and then checked against the address it answers with, so
    the exemption is never granted on the name alone. `port` and `source_type` select the listener
    that exemption applies to, and omitting either leaves the host on the ordinary path.
    """
    if check_oob_domain(host, team_id) is not None:
        return HostResolution(connect_host=None, error=OOB_DOMAIN_REFUSAL)

    if is_cloud() and (guard_error := _single_host_error(host)) is not None:
        _log_host_check(host, team_id, "block", "malformed_host", guard_error)
        return HostResolution(connect_host=None, error=guard_error)

    exempt_stage = _host_check_exemption(host, team_id)
    if exempt_stage is not None:
        _log_host_check(host, team_id, "allow", exempt_stage, None)
        return HostResolution(connect_host=host, error=None)

    normalized = _normalize_host(host)

    if normalized in {"localhost"}:
        _log_host_check(host, team_id, "block", "localhost", _INTERNAL_IP_ERROR)
        return HostResolution(connect_host=None, error=_INTERNAL_IP_ERROR)

    try:
        if not _is_safe_public_ip(host):
            _log_host_check(host, team_id, "block", "literal_ip", _INTERNAL_IP_ERROR)
            return HostResolution(connect_host=None, error=_INTERNAL_IP_ERROR)
    except ValueError:
        pass

    resolved_ips = _resolve_host_addresses(host)

    # The managed-warehouse check runs on the addresses this function just resolved, and only
    # then. A managed host answers with a private address by design, so it can never pass the
    # public-address check below, and it must never pass on its name alone either.
    if _managed_warehouse_exemption(host, team_id, port, source_type, resolved_ips) is not None:
        _log_host_check(host, team_id, "allow", "postwh_managed", None, resolved_ips)
        routable = prefer_routable_addresses(resolved_ips)
        return HostResolution(connect_host=routable[0], error=None, addresses=tuple(routable))

    return _check_resolved_ips(host, team_id, resolved_ips)


def _resolve_host_addresses(host: str) -> list[str]:
    """Every address `host` answers with, in resolver order.

    A lookup that cannot answer raises `TemporaryHostResolutionError` so the caller retries; a
    name that does not exist answers with an empty list, which `_check_resolved_ips` refuses.
    """
    try:
        addrinfo = run_with_deadline(
            lambda: socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP),
            timeout_seconds=HOST_RESOLUTION_TIMEOUT_SECONDS,
            thread_name="host-check-resolve",
        )
        return [str(sockaddr[0]) for *_meta, sockaddr in addrinfo]
    except DeadlineExceededError as e:
        # A resolver that does not answer is a blip too, and `getaddrinfo` has no timeout of its own.
        raise TemporaryHostResolutionError(host) from e
    except socket.gaierror as e:
        # A resolver blip is not a verdict on the host; refusing it would disable the schema.
        if is_temporary_resolution_failure(e):
            raise TemporaryHostResolutionError(host) from e
        return []
    except UnicodeError:
        # getaddrinfo IDNA-encodes the host, so a malformed hostname (e.g. a DNS label over 63
        # bytes) raises UnicodeError ("label too long") instead of gaierror. Either way the host
        # can't be resolved — return the actionable message rather than crashing.
        return []


def check_resolved_addresses(
    host: str,
    addresses: Sequence[str],
    team_id: int | None,
    *,
    port: int | None = None,
    source_type: str | None = None,
) -> HostResolution:
    """Apply the `resolve_safe_host` policy to addresses the caller resolved itself.

    For a client that looks `host` up on its own and dials that answer. `resolve_safe_host`
    resolves and pins in one step, which a client cannot use when it needs the hostname for SNI
    or wants to try several addresses in turn. Validating the client's own answer here keeps the
    guarantee: the set it validates is the set it dials, so a record that answers public on one
    lookup and private on the next has no second lookup to slip past.

    The same policy as `resolve_safe_host` applies, and `addresses` is returned whole so an
    approved caller still dials what it resolved. An empty `addresses` is a failed lookup and is
    refused, because letting the connection library resolve again would reopen the gap.

    A managed-warehouse host is approved only when the addresses the caller is about to dial are
    all configured ingress addresses, so an answer the caller resolved itself is checked exactly
    as one this module resolved would be.
    """
    if check_oob_domain(host, team_id, stage="oob_domain_resolved") is not None:
        return HostResolution(connect_host=None, error=OOB_DOMAIN_REFUSAL)

    if is_cloud() and (guard_error := _single_host_error(host)) is not None:
        _log_host_check(host, team_id, "block", "malformed_host", guard_error)
        return HostResolution(connect_host=None, error=guard_error)

    exempt_stage = _host_check_exemption(host, team_id)
    if exempt_stage is not None:
        _log_host_check(host, team_id, "allow", exempt_stage, None)
        return HostResolution(connect_host=host, error=None, addresses=tuple(addresses))

    checked = list(addresses)
    if _managed_warehouse_exemption(host, team_id, port, source_type, checked) is not None:
        _log_host_check(host, team_id, "allow", "postwh_managed", None, checked)
        return HostResolution(connect_host=host, error=None, addresses=tuple(checked))

    return _check_resolved_ips(host, team_id, checked)


_resolve_hostaddr_with_timeout = resolve_psycopg_hostaddr_with_timeout


def pinned_host_kwargs(
    host: str,
    *,
    port: int,
    connect_timeout: float,
    team_id: int | None,
    source_type: str | None = None,
) -> dict[str, str]:
    """Resolve `host` once, validate the answer, and return the libpq `host`/`hostaddr` pair that
    dials exactly those addresses.

    The hostname is repeated once per address because libpq pairs `host` and `hostaddr`
    positionally: the name keeps carrying SNI, which Neon and the Supabase pooler need, and every
    validated address stays in libpq's failover list. A failed lookup is refused rather than left
    to libpq, because that retry would be a second, unvalidated lookup. A lookup that times out,
    or that the resolver answers with "try again", raises `psycopg.OperationalError` so it stays
    retryable; only a name that does not exist is refused.

    An IP literal (the SSH tunnel's loopback bind), a Unix socket path, or an empty host has no
    lookup to race and comes back unchanged. Dev and test connect to local or fake hosts, so the
    lookup is skipped there, as in `_get_sslmode`.
    """
    if check_oob_domain(host, team_id) is not None:
        raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {OOB_DOMAIN_REFUSAL}")

    if host_lookup_is_skipped():
        return {"host": host}

    if is_cloud() and (guard_error := _single_host_error(host)) is not None:
        raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {guard_error}")

    if not is_resolvable_hostname(host):
        return {"host": host}

    addresses = _resolve_hostaddr_with_timeout(host, port, connect_timeout, raise_on_temporary_failure=True) or []
    resolution = check_resolved_addresses(host, addresses, team_id, port=port, source_type=source_type)
    if resolution.connect_host is None:
        raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {resolution.error or _INTERNAL_IP_ERROR}")
    if not resolution.addresses:
        # An exempt host whose lookup failed. The policy does not apply, and there is nothing to
        # pin, so libpq resolves the name itself as it did before.
        return {"host": host}

    return {
        "host": ",".join([host] * len(resolution.addresses)),
        "hostaddr": ",".join(resolution.addresses),
    }


def host_lookup_is_skipped() -> bool:
    """Dev and test connect to local or fake hosts, so the pins skip the lookup there, as `_get_sslmode` does."""
    return bool(settings.TEST or settings.DEBUG or settings.E2E_TESTING)


def _normalize_host(host: str) -> str:
    return host.lower().strip().rstrip(".")


def unbracket_host(host: str) -> str:
    """Return an IPv6 literal without the brackets it carries inside a `host:port` string.

    Both `_is_safe_public_ip` and the resolver want the bare address. Anything else, a hostname or
    an IPv4 literal, comes back unchanged.
    """
    inner = host.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        return host
    try:
        ipaddress.ip_address(inner[1:-1])
    except ValueError:
        return host
    return inner[1:-1]


def bracket_host(host: str) -> str:
    """Return an IPv6 address in the form a `host:port` string needs.

    The inverse of `unbracket_host`: a client that joins host and port with a colon cannot tell an
    IPv6 address from its own port. A hostname or an IPv4 address comes back unchanged.
    """
    stripped = host.strip()
    try:
        parsed = ipaddress.ip_address(stripped)
    except ValueError:
        return host
    return f"[{stripped}]" if parsed.version == 6 else host


# A DNS-1123 label. Stricter than `_HOST_LABEL`, which admits an underscore because some
# providers publish records with one. A managed warehouse host is a name PostHog issues, so
# nothing outside the strict set can be one.
_DNS_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)\Z")

_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)\Z")


def _is_single_host(host: str) -> bool:
    """Whether `host` names one endpoint: an IP literal, or one hostname with no separators.

    libpq reads a comma as a host list and a leading slash as a socket directory, so an
    exemption granted on the whole string would let the driver dial a part of it the policy
    never looked at.
    """
    normalized = _normalize_host(host)
    try:
        parsed = ipaddress.ip_address(normalized.strip("[]"))
    except ValueError:
        pass
    else:
        # A scope id ("fe80::1%eth0") selects an interface and is not part of the address. CPython
        # keeps whatever follows the "%" verbatim, commas and spaces included, so a host list can
        # ride through here and be split by the driver.
        return not isinstance(parsed, ipaddress.IPv6Address) or parsed.scope_id is None
    return 0 < len(normalized) <= 253 and all(_HOST_LABEL.match(label) for label in normalized.split("."))


def _single_host_error(host: str) -> str | None:
    """Why `host` is not one endpoint the drivers can dial as written, or None when it is.

    The drivers dial `host` as stored, so the string validated has to be that string. A name with
    characters outside ASCII is refused rather than converted, because the drivers hand the host to
    the resolver as raw bytes. Anything `strip()` or `rstrip(".")` would remove is refused too,
    because the resolver would then answer for a different name than the one dialed.
    """
    if not host.isascii():
        return _NON_ASCII_HOST_ERROR
    if host != host.strip() or host.endswith(".") or not _is_single_host(host):
        return _MALFORMED_HOST_ERROR
    return None


def _host_check_exemption(host: str, team_id: int | None) -> str | None:
    """Return the stage name that skips the address check entirely, or None when it applies.

    Only stages that do not depend on where the name resolves live here. A managed-warehouse host
    is checked against the address it resolves to instead, in `_managed_warehouse_exemption`, so
    that an exemption can never be granted on a name alone.
    """
    if not is_cloud():
        return "not_cloud"

    if get_instance_region() == "E2E":
        return "e2e"

    if team_id is not None and is_team_allowlisted_for_internal_hosts(team_id):
        return "team_allowlist"

    return None


def _managed_warehouse_exemption(
    host: str,
    team_id: int | None,
    port: int | None,
    source_type: str | None,
    addresses: list[str],
) -> str | None:
    """Whether `host` is this team's own managed warehouse at `addresses`, or None when it is not.

    The exemption the guard grants here is narrower than "this is a PostHog hostname". Every part
    of the destination has to agree with what the control plane says the team owns:

    - the host equals the control plane's host for the team's organization, so a guessed tenant
      label is refused and a source cannot reach a neighbour's warehouse;
    - the port is one the managed warehouse serves this source type on, so a Postgres source
      cannot be pointed at the gateway listener;
    - every resolved address is one of the configured ingress addresses, so a `postwh.com` record
      that is dangling or has been taken over cannot redirect the connection elsewhere.

    A missing port or source type denies, because the check cannot then confirm the destination
    is one the managed warehouse serves.
    """
    if not is_cloud():
        return None
    if port is None or source_type is None:
        return None
    if not _is_managed_warehouse_host(host):
        return None

    from products.warehouse_sources.backend.facade.models import MANAGED_WAREHOUSE_SOURCE_PREFIX  # noqa: PLC0415

    # The connector gateway worker has no database, so Django sends the target and the ingress addresses.
    gateway_context = current_gateway_context(team_id)
    if gateway_context is not None:
        target = gateway_context.managed_warehouse_target
        ingress_ips = gateway_context.managed_warehouse_ingress_ips
    else:
        from products.managed_warehouse.backend.facade.api import (  # noqa: PLC0415
            get_managed_warehouse_target,
            managed_warehouse_ingress_ips,
        )

        organization_id = _managed_warehouse_organization_id(team_id)
        if organization_id is None:
            return None
        target = get_managed_warehouse_target(organization_id, source_type=source_type)
        ingress_ips = managed_warehouse_ingress_ips()

    if target is None:
        return None
    if not target.accepts(_normalize_host(host), port, addresses, ingress_ips):
        return None

    logger.info(
        "data_imports.managed_warehouse_exemption",
        host=host,
        port=port,
        source_type=source_type,
        team_id=team_id,
        prefix=MANAGED_WAREHOUSE_SOURCE_PREFIX,
    )
    return "postwh_managed"


def _is_managed_warehouse_host(host: str) -> bool:
    """Whether `host` has the shape of a managed warehouse tenant endpoint.

    This is a cheap prefilter in front of the control-plane read, never an authorization on its
    own. It matches exactly one DNS label under one of the deployment's `dw` zones: the apex, a
    nested subdomain and a trailing dot all fail.
    """
    normalized = _normalize_host(host)
    if normalized != host:
        # The comparison in `_managed_warehouse_exemption` uses the normalized form, so a host
        # that differs from it is refused here rather than normalized twice.
        return False
    for suffix in _managed_warehouse_host_suffixes():
        if not normalized.endswith(suffix):
            continue
        label = normalized[: -len(suffix)]
        if _DNS_LABEL.match(label):
            return True
    return False


def _managed_warehouse_host_suffixes() -> tuple[str, ...]:
    """The `dw` zones this deployment serves managed warehouses under."""
    from products.managed_warehouse.backend.facade.api import managed_warehouse_domain  # noqa: PLC0415

    return (f".dw.{managed_warehouse_domain()}",)


def _managed_warehouse_organization_id(team_id: int | None) -> str | None:
    if team_id is None:
        return None
    from products.managed_warehouse.backend.facade.api import get_org_id_for_team  # noqa: PLC0415

    try:
        return get_org_id_for_team(team_id)
    except Exception:
        # A team lookup that fails denies the exemption rather than failing the connect.
        logger.exception("data_imports.managed_warehouse_team_lookup_failed", team_id=team_id)
        return None


def check_oob_domain(host: str, team_id: int | None, stage: str = "oob_domain") -> str | None:
    """The listed out-of-band interaction domain this host belongs to, or None.

    Runs before the exemptions, so an allowlisted team is refused too, and before the resolve,
    because the lookup alone confirms the path to whoever runs the collaborator. `stage` tells a
    reader which call site produced the line, so a count does not double on the pinned paths.

    The caller refuses the host. This function only matches and records.
    """
    if not is_cloud():
        return None

    try:
        oob_domain = matched_oob_domain(unbracket_host(host))
    except Exception:
        # A fault in the matcher must not fail a customer's sync. The caller goes on to the
        # address checks, which is where every host stood before this list existed.
        logger.exception("data_imports.oob_domain_check_failed", host=host, team_id=team_id)
        return None

    if oob_domain is not None:
        _log_host_check(host, team_id, "block", stage, oob_domain)
    return oob_domain


def _check_resolved_ips(host: str, team_id: int | None, resolved_ips: list[str]) -> HostResolution:
    if not resolved_ips:
        _log_host_check(host, team_id, "block", "dns_failure", _DNS_FAILURE_ERROR)
        normalized = _normalize_host(host)
        if "." not in normalized and ":" not in normalized:
            return HostResolution(connect_host=None, error=_SHORT_HOST_NAME_ERROR)
        return HostResolution(
            connect_host=None,
            error=(
                f"Couldn't resolve the host '{host}'. "
                "Check that it's spelled correctly and reachable from the public internet."
            ),
        )

    for resolved_ip in resolved_ips:
        if not _is_safe_public_ip(resolved_ip):
            _log_host_check(host, team_id, "block", "resolved_ip", _INTERNAL_IP_ERROR, resolved_ips)
            return HostResolution(connect_host=None, error=_INTERNAL_IP_ERROR)

    _log_host_check(host, team_id, "allow", "resolved_ip", None, resolved_ips)
    # getaddrinfo returns addresses in the order the resolver prefers, which is the order a
    # connect would try them in. Pinning the first one gives up that fallback: if it is down,
    # nothing tries the next. Every address in the list passed the check above, so this costs
    # availability on multi-address hosts, not safety.
    #
    # That order is IPv6-first for a dual-stack host (RFC 6724), so on an IPv4-only worker the
    # pinned address is one nothing can route to and the connection can never succeed. Order by
    # what this host can actually reach before pinning.
    routable = prefer_routable_addresses(resolved_ips)
    return HostResolution(connect_host=routable[0], error=None, addresses=tuple(routable))


def _log_host_check(
    host: str,
    team_id: int | None,
    decision: str,
    stage: str,
    reason: str | None,
    resolved_ips: list[str] | None = None,
) -> None:
    if decision == "block":
        log_fn = logger.warning  # SSRF attempt — always logged
    elif stage in ("not_cloud", "e2e"):
        log_fn = logger.debug  # never fires on cloud / spammy on self-hosted
    else:
        log_fn = logger.info

    log_fn(
        "data_imports.host_check",
        host=host,
        team_id=team_id,
        decision=decision,
        stage=stage,
        reason=reason,
        resolved_ips=resolved_ips,
    )


def log_connection_open(
    *,
    db_host: str,
    db_port: int | str | None = None,
    via: str = "direct",
    ssh_host: str | None = None,
    ssh_port: int | str | None = None,
    team_id: int | None = None,
    **fields: Any,
) -> None:
    """Emit `data_imports.connection_open` — one line per outbound connection to a customer host."""
    event_fields: dict[str, Any] = {"db_host": db_host, "via": via, **fields}
    for key, value in (("db_port", db_port), ("ssh_host", ssh_host), ("ssh_port", ssh_port), ("team_id", team_id)):
        if value is not None:
            event_fields[key] = value
    logger.info("data_imports.connection_open", **event_fields)


def _enabled_ssh_tunnel(config) -> Any | None:
    """Return the config's SSH tunnel settings when enabled, else None.

    The single predicate for both the connection log and the tunnel/direct branch,
    so the logged `via` can never disagree with the path actually taken.
    """
    ssh = getattr(config, "ssh_tunnel", None)
    return ssh if ssh and ssh.enabled else None


class TunnelTargetConfig(Protocol):
    """A source config with the database address that a tunnel forwards to."""

    @property
    def host(self) -> str: ...

    @property
    def port(self) -> int: ...


def uses_ssh_tunnel(config: Config) -> bool:
    """Whether a parsed source config connects through an enabled SSH tunnel. False for sources without one."""
    return _enabled_ssh_tunnel(config) is not None


@contextmanager
def _logged_connection(config, team_id: int | None) -> Generator[None]:
    ssh = _enabled_ssh_tunnel(config)
    if ssh is not None:
        via, ssh_host, ssh_port = "ssh_tunnel", ssh.host, ssh.port
    else:
        via, ssh_host, ssh_port = "direct", None, None
    log_connection_open(
        db_host=config.host,
        db_port=config.port,
        via=via,
        ssh_host=ssh_host,
        ssh_port=ssh_port,
        team_id=team_id,
    )
    try:
        yield
    except Exception as e:
        # Coarse by design: the block spans the whole connection lifetime, so this also
        # catches mid-sync errors — error_type disambiguates, and a down tunnel retrying
        # is exactly the pattern this exists to make visible.
        logger.warning(
            "data_imports.connection_error",
            db_host=config.host,
            via=via,
            error_type=type(e).__name__,
            error=str(e)[:200],
            **({"db_port": config.port} if config.port is not None else {}),
            **({"team_id": team_id} if team_id is not None else {}),
        )
        raise


def _require_loopback(host: str) -> str:
    """Refuse to treat a non-loopback address as a tunnel bind.

    ClickHouse skips the egress proxy for tunneled connections on the strength of the tunnel
    branch only ever yielding its own loopback bind address (`SSHTunnel.get_tunnel` pins
    `local_bind_address` to 127.0.0.1). That invariant lives in a different file from the
    bypass, so enforce it where the address is produced: if a future change makes this branch
    yield anything else — a fallback to the configured host, a non-loopback bind — the proxy
    bypass would silently extend to it, and this raises instead.
    """
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise Exception(f"SSH tunnel bound to non-loopback address {host!r}; refusing to use it")
    return host


def _checked_connect_host(
    host: str,
    team_id: int | None,
    refusal_prefix: str,
    *,
    port: int | None = None,
    source_type: str | None = None,
) -> str:
    """Return the address `resolve_safe_host` approves for `host`, or raise `HostNotAllowedError`."""
    resolution = resolve_safe_host(host, team_id, port=port, source_type=source_type)
    if resolution.connect_host is None:
        raise HostNotAllowedError(f"{refusal_prefix}: {resolution.error or _INTERNAL_IP_ERROR}")
    return resolution.connect_host


def _pinned_ssh_host(ssh_config, team_id: int | None) -> str:
    """Resolve the SSH host and return the address to open the tunnel to.

    Enforced here, at the connect, rather than left to `ssh_tunnel_is_valid` at the API layer.
    That validation runs when a source is created, updated, or directly queried, but the sync
    path goes from the stored config straight to the tunnel, so a host that resolved to a
    public address at setup is never re-checked on any later scheduled run. The SSH hop is a
    raw socket that no egress proxy sees, which makes this check the only thing in its path.
    """
    return _checked_connect_host(ssh_config.host, team_id, SSH_TUNNEL_HOST_NOT_ALLOWED_ERROR)


@frozen
class DialTarget:
    """Where `pinned_connect_host` sends a connection.

    `host` is the address to dial, in brackets when it is IPv6, so it joins a port with a colon.
    `tls_server_name` is the configured hostname, which the server certificate must match once
    the dial goes to an address. It is None when the configured host is itself an address.
    """

    host: str
    tls_server_name: str | None


def pinned_connect_host(host: str, team_id: int | None) -> DialTarget:
    """Resolve `host` and return the address to dial and the name to check TLS against.

    For a source whose client dials the host itself, on a raw socket that no egress proxy sees.
    A client that takes the hostname resolves it a second time, and a record with a short TTL can
    answer public for the check and private for that second lookup. Dialling the address the check
    approved closes that race, so the hostname goes to TLS separately.

    `host` can be an IPv6 address in brackets, the form a `host:port` string needs. The brackets
    come off here rather than in `resolve_safe_host`. The database drivers dial the host as written
    and cannot dial the bracketed form, so their check must keep refusing it.
    """
    lookup_host = unbracket_host(host)
    connect_host = _checked_connect_host(lookup_host, team_id, DATABASE_HOST_NOT_ALLOWED_ERROR)
    return DialTarget(
        host=bracket_host(connect_host),
        tls_server_name=lookup_host if is_resolvable_hostname(lookup_host) else None,
    )


def _check_direct_host(config: TunnelTargetConfig, team_id: int | None, source_type: str | None = None) -> None:
    """Refuse a direct database connection to a host that resolves somewhere internal.

    The connect-time counterpart to `is_database_host_valid`, which runs at the API layer on
    create, update, and direct query. The sync path goes from the stored config straight to the
    connection, so without this a host that resolved to a public address at setup is never
    re-checked on any later scheduled run. A direct database connection is a raw socket, so the
    HTTP egress proxy is not in its path either.

    Unlike `_pinned_ssh_host` this checks without pinning, because the `(host, port)` this
    layer yields has to stay the hostname: the clients need it for SNI and for multi-address
    failover. So on its own this closes the standing exposure, not the resolve-to-connect race.
    The Postgres and Redshift clients close that race themselves: `pinned_host_kwargs` in
    this module resolves the host once, validates that answer with `check_resolved_addresses`,
    and dials exactly those addresses through libpq's `host`/`hostaddr` pair. The MySQL client
    resolves the host itself, validates the answer with `check_resolved_addresses`, and dials
    it on a socket it opens, so the hostname still reaches TLS. The MSSQL client dials the addresses
    `resolve_safe_host` approves, and sends the hostname in the login. An Azure SQL host, whose
    gateway routes on the name, is dialled by its hostname, and for those hosts this check is the
    only one.

    A `team_id` of None fails closed. It changes nothing for a customer team, whose result is the
    same either way; it only costs the internal-host exemption on entry points that don't carry a
    team yet.

    The resolve inside `resolve_safe_host` stops at `HOST_RESOLUTION_TIMEOUT_SECONDS`, so a stalled
    resolver fails fast and retryably.
    """
    _checked_connect_host(
        config.host, team_id, DATABASE_HOST_NOT_ALLOWED_ERROR, port=config.port, source_type=source_type
    )


# sshtunnel reports every failure to reach the gateway with the same wording. `_create_tunnels`
# swallows the DNS error, the refused socket and the rejected credentials alike, and then `start`
# raises a fixed "Could not establish session to SSH gateway". `Any_Source_Errors` classifies that
# message as non-retryable, so a single failed connect disables every table under the source, and a
# bastion that was restarting costs a customer their whole sync. Retry the connect before giving up.
# The budget is bounded, so a wrong credential or a host that is really gone reaches the same
# classification it reaches today, about 14 seconds later.
_SSH_TUNNEL_CONNECT_BACKOFF_SECONDS: tuple[float, ...] = (2.0, 4.0, 8.0)

# A new source starts every table's first sync at once, and each sync opens its own tunnel. A
# bastion that limits how many handshakes it takes at a time (sshd's MaxStartups or
# PerSourcePenalties, or a firewall rate limit) resets most of them before it sends its banner.
# Two changes keep that burst from switching off every table. Each wait is jittered, so the
# syncs stop retrying in lockstep. And a reset before the banner, which proves the bastion is up,
# gets these extra attempts, so the retries spread over about a minute instead of 14 seconds.
# Only a Temporal activity gets them. A web request, such as a source check or a direct SQL query,
# keeps the short budget, because a wrong port or a firewall can show the same reset.
_SSH_GATEWAY_BUSY_EXTRA_BACKOFF_SECONDS: tuple[float, ...] = (16.0, 30.0)
_SSH_TUNNEL_CONNECT_JITTER = (0.5, 1.5)

# paramiko raises a bare, message-less EOFError when the SSH gateway accepts the TCP connection
# but closes it during the handshake itself — a non-SSH service on the port, a bastion refusing
# PostHog's IPs, or a proxy resetting the stream. sshtunnel doesn't wrap it (it only translates
# *auth* failures into BaseSSHTunnelForwarderError), so it escapes with an empty `str()`, matching
# no non-retryable rule and retrying forever. Translate it into this stable, classifiable message
# instead. Postgres registers it in `PostgresSource.get_non_retryable_errors`; other sources using
# this mixin at least get a readable message in place of a bare "EOFError".
SSH_HANDSHAKE_EOF_ERROR = "SSH gateway closed the connection during the SSH handshake"


class SSHTunnelConnectError(Exception):
    """The SSH tunnel did not open, for a reason sshtunnel does not wrap in BaseSSHTunnelForwarderError."""


def _release_failed_forwarder(forwarder: SSHTunnelForwarder) -> None:
    """Release the sockets and threads a failed `start` left behind.

    `start` raises after `_create_tunnels` has already built the local forward servers, and a
    forwarder cannot be started a second time, so every attempt needs a new forwarder and the
    failed one has to let go of its resources first.
    """
    if forwarder.is_active:
        try:
            forwarder.stop(force=True)
        except Exception as e:
            logger.debug("data_imports.ssh_tunnel_cleanup_failed", error=str(e)[:200])
        return

    # sshtunnel creates the local servers even when gateway authentication fails, but it raises
    # before starting their serve_forever threads. Its stop() calls shutdown() on those servers,
    # which waits forever for an unstarted thread. Close their sockets and transport directly.
    for server in forwarder._server_list:
        try:
            server.server_close()
        except Exception as e:
            logger.debug("data_imports.ssh_tunnel_cleanup_failed", error=str(e)[:200])
    forwarder._server_list = []
    forwarder.tunnel_is_up = {}

    transport = getattr(forwarder, "_transport", None)
    if transport is not None:
        for method in (transport.close, transport.stop_thread):
            try:
                method()
            except Exception as e:
                logger.debug("data_imports.ssh_tunnel_cleanup_failed", error=str(e)[:200])


def _record_gateway_errors(forwarder: SSHTunnelForwarder) -> list[Exception]:
    """Collect the errors the forwarder hits while it connects to the gateway.

    sshtunnel catches them in `_create_tunnels`, logs them and raises one fixed message, so this
    wraps the forwarder's own connect step to keep the cause.
    """
    errors: list[Exception] = []
    connect = forwarder._connect_to_gateway

    def recording_connect():
        try:
            return connect()
        except Exception as e:
            errors.append(e)
            raise

    forwarder._connect_to_gateway = recording_connect  # ty: ignore[invalid-assignment]
    return errors


def _gateway_dropped_before_banner(error: Exception) -> bool:
    # paramiko wraps the socket error of its banner read in SSHException, so the reset or EOF is
    # the context of that exception.
    return isinstance(error, paramiko.SSHException) and isinstance(error.__context__, ConnectionResetError | EOFError)


@contextmanager
def _connected_ssh_tunnel(
    ssh_tunnel: SSHTunnel, config: TunnelTargetConfig, *, ssh_host: str
) -> Generator[SSHTunnelForwarder]:
    """Yield a started forwarder, retrying a failed connect to the gateway.

    The retry covers the connect only. Once the tunnel is up, the caller's body runs inside the
    forwarder's own context, so a tunnel that drops part way through a sync still propagates on its
    first occurrence instead of restarting the sync.
    """
    backoff = _SSH_TUNNEL_CONNECT_BACKOFF_SECONDS
    attempt = 0
    with ExitStack() as stack:
        while True:
            forwarder = ssh_tunnel.get_tunnel(config.host, config.port, ssh_host=ssh_host)
            gateway_errors = _record_gateway_errors(forwarder)
            try:
                tunnel = stack.enter_context(forwarder)
            except BaseSSHTunnelForwarderError:
                _release_failed_forwarder(forwarder)
                gateway_busy = any(_gateway_dropped_before_banner(e) for e in gateway_errors)
                if gateway_busy and activity.in_activity():
                    backoff = _SSH_TUNNEL_CONNECT_BACKOFF_SECONDS + _SSH_GATEWAY_BUSY_EXTRA_BACKOFF_SECONDS
                if attempt >= len(backoff):
                    raise
                logger.warning(
                    "data_imports.ssh_tunnel_connect_retry",
                    attempt=attempt + 1,
                    attempts=len(backoff) + 1,
                    gateway_busy=gateway_busy,
                )
                time.sleep(backoff[attempt] * random.uniform(*_SSH_TUNNEL_CONNECT_JITTER))
                attempt += 1
                continue
            except EOFError as e:
                # Not one of the retried gateway-connect failures above, and retrying a dead
                # handshake would just re-dial a port that isn't speaking SSH.
                _release_failed_forwarder(forwarder)
                raise SSHTunnelConnectError(SSH_HANDSHAKE_EOF_ERROR) from e
            yield tunnel
            return


@contextmanager
def open_ssh_tunnel(
    config: TunnelTargetConfig, team_id: int | None = None, source_type: str | None = None
) -> Generator[tuple[str, int]]:
    """Yield `(host, port)` for a database connection, going through an SSH tunnel if configured."""
    with _logged_connection(config, team_id):
        ssh_config = _enabled_ssh_tunnel(config)
        if ssh_config is not None:
            ssh_tunnel = SSHTunnel.from_config(ssh_config)

            with _connected_ssh_tunnel(ssh_tunnel, config, ssh_host=_pinned_ssh_host(ssh_config, team_id)) as tunnel:
                if tunnel is None:
                    raise SSHTunnelConnectError("Can't open tunnel to SSH server")

                yield _require_loopback(tunnel.local_bind_host), tunnel.local_bind_port
        else:
            _check_direct_host(config, team_id, source_type)
            yield config.host, config.port


def make_ssh_tunnel_factory(
    config, team_id: int | None = None, source_type: str | None = None
) -> Callable[[], _GeneratorContextManager[tuple[str, int]]]:
    """Return a zero-arg factory that opens a fresh `open_ssh_tunnel(config)` context each call.

    The dlt pipeline factories accept a tunnel-factory callable so the tunnel can be
    (re)opened inside the pipeline process.
    """
    ssh_config = _enabled_ssh_tunnel(config)
    if ssh_config is not None:
        ssh_tunnel = SSHTunnel.from_config(ssh_config)

        @contextmanager
        def with_ssh_func() -> Generator[tuple[str, int]]:
            with _logged_connection(config, team_id):
                # Resolved per reopen, not once when the factory is built, so a long-running
                # sync that reopens the tunnel re-checks the host each time.
                with _connected_ssh_tunnel(
                    ssh_tunnel, config, ssh_host=_pinned_ssh_host(ssh_config, team_id)
                ) as tunnel:
                    if tunnel is None:
                        raise SSHTunnelConnectError("Can't open tunnel to SSH server")
                    yield _require_loopback(tunnel.local_bind_host), tunnel.local_bind_port

        return with_ssh_func

    @contextmanager
    def without_ssh_func():
        with _logged_connection(config, team_id):
            # Checked per reopen, not once when the factory is built, so a long-running
            # sync that reconnects re-checks the host each time.
            _check_direct_host(config, team_id, source_type)
            yield config.host, config.port

    return without_ssh_func


class SSHTunnelMixin:
    """Mixin for sources that support SSH tunnels"""

    def with_ssh_tunnel(
        self, config, team_id: int | None = None, source_type: str | None = None
    ) -> _GeneratorContextManager[tuple[str, int]]:
        return open_ssh_tunnel(config, team_id, source_type)

    def make_ssh_tunnel_func(
        self, config, team_id: int | None = None, source_type: str | None = None
    ) -> Callable[[], _GeneratorContextManager[tuple[str, int]]]:
        return make_ssh_tunnel_factory(config, team_id, source_type)

    def ssh_tunnel_enabled(self, config) -> bool:
        """Whether the tunnel helpers above will tunnel rather than connect directly.

        For callers that need to know which branch was taken, because the `(host, port)` they
        receive means something different in each case: a tunnel yields our own local bind
        address, while a direct connection yields the user's configured host. Shares
        `_enabled_ssh_tunnel` with the branch itself so the two cannot drift apart.
        """
        return _enabled_ssh_tunnel(config) is not None

    def ssh_tunnel_is_valid(self, config, team_id: int) -> tuple[bool, str | None]:
        if hasattr(config, "ssh_tunnel") and config.ssh_tunnel and config.ssh_tunnel.enabled:
            # `SSHTunnel.from_config` asserts on host, port and auth type. A bare `AssertionError`
            # has no message, so the caller can only show generic invalid-credentials copy.
            if not config.ssh_tunnel.host:
                return False, "SSH tunnel host is required"

            is_host_valid, host_errors = _is_host_safe(config.ssh_tunnel.host, team_id)
            if not is_host_valid:
                return False, f"SSH tunnel host not allowed: {host_errors}"

            if not config.ssh_tunnel.port:
                return False, "SSH tunnel port is required"

            if not config.ssh_tunnel.auth.type:
                return False, "SSH tunnel authentication type is required"

            ssh_tunnel = SSHTunnel.from_config(config.ssh_tunnel)
            is_auth_valid, auth_errors = ssh_tunnel.is_auth_valid()
            if not is_auth_valid:
                return is_auth_valid, auth_errors

            is_port_valid, port_errors = ssh_tunnel.has_valid_port()
            if not is_port_valid:
                return is_port_valid, port_errors

            is_host_key_valid, host_key_errors = ssh_tunnel.is_host_key_valid()
            if not is_host_key_valid:
                return is_host_key_valid, host_key_errors

        return True, None


_MAX_INTEGRATION_FETCH_ATTEMPTS = 4


def _integration_fetch_backoff_sleep(attempt: int) -> None:
    """Sleep before the next integration-fetch retry: linear growth capped at 30s (2s, 4s, 6s, ...)."""
    time.sleep(min(2 * attempt, 30))


class OAuthMixin:
    """Mixin for OAuth-based sources"""

    def get_oauth_integration(self, integration_id: int, team_id: int) -> IntegrationRecord:
        """Get OAuth integration from integration ID.

        Temporal activities run in a long-lived worker outside Django's request cycle, so a pooled
        Postgres connection can be closed server-side while idle, or the connection pooler can
        reject the query with a wait timeout when the pool is saturated. Both surface as a transient
        ``OperationalError`` that clears on a healthy connection, so this idempotent lookup is
        retried with backoff before failing the whole import on a momentary blip. A failed query
        marks its connection unusable, so ``close_old_connections()`` evicts it between attempts and
        the next attempt runs on a fresh one; the sleep lets a saturated pool drain. A genuinely
        missing integration is surfaced as the stable, non-retryable ``ValueError`` and is not
        retried. A row that is not an OAuth row counts as missing.
        """
        if not integration_id:
            raise ValueError(f"Missing integration ID")

        attempt = 0
        while True:
            try:
                integration = IntegrationManager.any.get(team_id, integration_id)
            except IntegrationNotFound:
                raise ValueError(f"Integration not found: {integration_id}") from None
            except OperationalError:
                attempt += 1
                if attempt >= _MAX_INTEGRATION_FETCH_ATTEMPTS:
                    raise
                close_old_connections()
                _integration_fetch_backoff_sleep(attempt)
                continue
            # The reference does not name its kind here, so the read covers every kind. A row of another
            # auth type (for example a token row of an OAuth kind) has no OAuth tokens to read or refresh.
            if integration.auth_type != AuthType.OAUTH:
                raise ValueError(f"Integration not found: {integration_id}")
            return integration

    def get_oauth_accounts(
        self, integration_id: int, team_id: int, search: str | None = None
    ) -> list[IntegrationAccount]:
        # The account picker lives in the source: each OAuth source maps its provider's accounts onto
        # the shared IntegrationAccount contract, served by one generic endpoint. `search` is an optional
        # query for sources whose account/resource list is large enough to filter server-side (e.g. GitHub
        # repositories); small-list sources may ignore it and let the endpoint filter the result.
        raise NotImplementedError(f"{type(self).__name__} does not support listing OAuth accounts")


# Contravariant because the config only ever appears as a parameter: a source narrows it to its
# own generated config class, which a plain `Config` annotation would reject as unsubstitutable.
_CredentialConfig = TypeVar("_CredentialConfig", bound=Config, contravariant=True)


class CredentialAccountsMixin(Generic[_CredentialConfig]):
    """Account listing for a source whose credentials are typed into the connect form.

    The OAuth twin above reads its credentials from an `Integration` row, so the caller passes an id
    and the token never leaves the server. Here the credentials are still in the form — the user has
    not submitted them yet, which is the point: the account id they need is only discoverable by
    calling the provider with the rest of what they typed.

    Implementations take an already-parsed source config, so a half-filled form fails the same way it
    would on connect rather than somewhere inside provider code.
    """

    def get_credential_accounts(
        self, config: _CredentialConfig, team_id: int, api_version: str | None = None
    ) -> list[IntegrationAccount]:
        raise NotImplementedError(f"{type(self).__name__} does not support listing accounts from credentials")


class ValidateDatabaseHostMixin:
    """Mixin for database-based sources to validate connection host"""

    def is_database_host_valid(
        self,
        host: str,
        team_id: int,
        using_ssh_tunnel: bool = False,
        *,
        port: int | None = None,
        source_type: str | None = None,
    ) -> tuple[bool, str | None]:
        if using_ssh_tunnel:
            return True, None

        is_valid, error = _is_host_safe(host, team_id, port=port, source_type=source_type)
        if not is_valid and error == _INTERNAL_IP_ERROR:
            # Direct (non-tunneled) connection, so reaching a private database through a public
            # SSH bastion is a genuine workaround worth pointing at.
            return is_valid, f"{error} If your database isn't publicly reachable, connect through an SSH tunnel."
        return is_valid, error
