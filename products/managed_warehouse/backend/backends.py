"""Which backends an organization's managed warehouse has, read from the control plane.

An organization can have a DuckLake backend and a Hoglake backend at once. They are two unrelated targets, and each
has its own status. The single backend value of `backfill_trino.trino_backend_for` stays the kind of the per-org
Trino catalog.

Unlike that value, the set of backends can change: an operator enables or disables Hoglake. The read here is
therefore cached for a short time only.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import cast, get_args

import structlog

from products.managed_warehouse.backend.facade.contracts import (
    DuckLakeBackendStatus,
    HoglakeBackendState,
    HoglakeBackendStatus,
    WarehouseBackends,
)

LOGGER = structlog.get_logger(__name__)

# An operator's enable or disable shows within a minute. Every sync of every team of an organization reads this, so a
# longer-lived answer would save calls, and a shorter one would send a control-plane call for each of them.
BACKENDS_CACHE_TTL_SECONDS = 60.0
# An answer of "not reported" comes from an old control plane or a failed call. It is kept briefly so that an outage
# does not turn every sync into a call that waits for the timeout.
UNREPORTED_CACHE_TTL_SECONDS = 15.0
BACKENDS_READ_TIMEOUT_SECONDS = 3

# Hoglake states in which the organization's imports can be written to it.
_HOGLAKE_WRITABLE_STATES: frozenset[str] = frozenset({"provisioned", "ready"})
_HOGLAKE_STATES: frozenset[str] = frozenset(get_args(HoglakeBackendState))

# The monotonic time each cached answer expires at, with the answer. None means "not reported".
_cache: dict[str, tuple[float, WarehouseBackends | None]] = {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _parse_ducklake(raw: object) -> DuckLakeBackendStatus | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("enabled"), bool) or not isinstance(raw.get("state"), str):
        return None
    return DuckLakeBackendStatus(
        enabled=raw["enabled"],
        state=raw["state"],
        ready=raw.get("ready") is True,
        status_message=_text(raw.get("status_message")),
        trino_catalog=_text(raw.get("trino_catalog")),
    )


def _parse_hoglake(raw: object) -> HoglakeBackendStatus | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("enabled"), bool):
        return None
    state = raw.get("state")
    if state not in _HOGLAKE_STATES:
        return None
    return HoglakeBackendStatus(
        enabled=raw["enabled"],
        state=cast(HoglakeBackendState, state),
        ready=raw.get("ready") is True,
        write_ready=raw.get("write_ready") is True,
        status_message=_text(raw.get("status_message")),
        trino_catalog=_text(raw.get("trino_catalog")),
        deletion_protected=raw.get("deletion_protected") is True,
    )


def parse_backends(raw: Mapping[str, object] | None) -> WarehouseBackends | None:
    """The typed backends of the control plane's `backends` object.

    None means the control plane did not report the object, as an older one does not. An object with no usable entry
    is a report of no backends. Unknown keys and malformed entries are dropped: a backend whose entry cannot be read
    counts as not attached, which keeps every decision that needs a backend off.
    """
    if not isinstance(raw, Mapping):
        return None
    for key in raw.keys() - {"ducklake", "hoglake"}:
        LOGGER.debug("ignoring_unknown_warehouse_backend", backend=str(key)[:40])
    return WarehouseBackends(ducklake=_parse_ducklake(raw.get("ducklake")), hoglake=_parse_hoglake(raw.get("hoglake")))


def remember_backends(organization_id: str, backends: WarehouseBackends | None) -> None:
    ttl = UNREPORTED_CACHE_TTL_SECONDS if backends is None else BACKENDS_CACHE_TTL_SECONDS
    _cache[str(organization_id)] = (time.monotonic() + ttl, backends)


def backends_for(organization_id: str, *, use_cache: bool = True) -> WarehouseBackends | None:
    """The organization's backends, or None when the control plane does not report them.

    A failed call counts as not reported and never raises, so a caller on a hot path cannot be broken by it.
    """
    organization_id = str(organization_id)
    cached = _cache.get(organization_id)
    if use_cache and cached is not None and time.monotonic() < cached[0]:
        return cached[1]

    from products.managed_warehouse.backend.presentation.views import cp_backends_for  # noqa: PLC0415

    try:
        backends = cp_backends_for(organization_id)
    except Exception:
        LOGGER.warning("warehouse_backends_read_failed", organization_id=organization_id, exc_info=True)
        backends = None
    remember_backends(organization_id, backends)
    return backends


def has_writable_hoglake(backends: WarehouseBackends | None) -> bool | None:
    """Whether the organization has Hoglake enabled beside its DuckLake backend, and imports can be written to it.

    None when the backends are not reported. An organization whose only backend is Hoglake is False: its primary
    registration already writes to Hoglake, so there is no second target.
    """
    if backends is None:
        return None
    hoglake = backends.hoglake
    return (
        backends.ducklake is not None
        and hoglake is not None
        and hoglake.enabled
        and hoglake.state in _HOGLAKE_WRITABLE_STATES
    )


def second_import_target_for(organization_id: str, *, use_cache: bool = True) -> bool | None:
    """Whether the organization's data imports also go to Hoglake. None when that is not known."""
    return has_writable_hoglake(backends_for(organization_id, use_cache=use_cache))
