import pytest
from unittest.mock import MagicMock, patch

from products.managed_warehouse.backend import backends as backends_module
from products.managed_warehouse.backend.backends import backends_for
from products.managed_warehouse.backend.facade.contracts import (
    DuckLakeBackendStatus,
    HoglakeBackendStatus,
    WarehouseBackends,
)

ORG = "0194d640-5db4-0000-6cde-48d6114c0f99"
_VIEWS = "products.managed_warehouse.backend.presentation.views.cp_backends_for"

_DUCKLAKE = DuckLakeBackendStatus(enabled=True, state="ready", ready=True, status_message="", trino_catalog="org_acme")


def _hoglake(*, enabled: bool = True, state: str = "ready") -> HoglakeBackendStatus:
    return HoglakeBackendStatus(
        enabled=enabled,
        state=state,  # type: ignore[arg-type]
        ready=state == "ready",
        write_ready=state == "ready",
        status_message="",
        trino_catalog="hoglake",
        deletion_protected=False,
    )


@pytest.fixture(autouse=True)
def _empty_cache():
    backends_module._cache.clear()
    yield
    backends_module._cache.clear()


def test_the_backends_are_cached_briefly_and_a_change_shows_after_expiry() -> None:
    answers = [WarehouseBackends(ducklake=_DUCKLAKE), WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake())]
    with patch(_VIEWS, side_effect=answers) as read, patch.object(backends_module.time, "monotonic") as clock:
        clock.return_value = 1000.0
        assert backends_for(ORG) == answers[0]
        assert backends_for(ORG) == answers[0]
        assert read.call_count == 1
        clock.return_value = 1000.0 + backends_module.BACKENDS_CACHE_TTL_SECONDS + 1
        assert backends_for(ORG) == answers[1]
        assert read.call_count == 2


def test_a_failed_read_is_not_known_and_is_not_retried_at_once() -> None:
    with patch(_VIEWS, side_effect=RuntimeError("hogtower is down")) as read:
        assert backends_for(ORG) is None
        assert read.call_count == 1


def test_a_warehouse_read_primes_the_cache_so_the_status_page_does_not_wait_for_expiry() -> None:
    backends_module.remember_backends(ORG, WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake()))

    with patch(_VIEWS, new=MagicMock(side_effect=AssertionError)):
        assert backends_for(ORG) is not None
