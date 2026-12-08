import pytest
from unittest.mock import MagicMock, patch

from products.managed_warehouse.backend import backends as backends_module
from products.managed_warehouse.backend.backends import backends_for, has_writable_hoglake, second_import_target_for
from products.managed_warehouse.backend.facade import access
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


@pytest.mark.parametrize(
    "backends, expected",
    [
        (WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake(state="ready")), True),
        (WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake(state="provisioned")), True),
        (WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake(state="pending")), False),
        (WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake(state="failed")), False),
        (WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake(enabled=False)), False),
        (WarehouseBackends(ducklake=_DUCKLAKE), False),
        # A Hoglake-only organization already writes its primary registration to Hoglake.
        (WarehouseBackends(hoglake=_hoglake()), False),
        (WarehouseBackends(), False),
        (None, None),
    ],
    ids=[
        "ready",
        "provisioned",
        "pending",
        "failed",
        "disabled",
        "no_hoglake",
        "hoglake_only",
        "reported_empty",
        "not_reported",
    ],
)
def test_a_second_import_target_needs_an_enabled_hoglake_beside_ducklake(
    backends: WarehouseBackends | None, expected: bool | None
) -> None:
    assert has_writable_hoglake(backends) is expected


def test_the_backends_are_cached_briefly_and_a_change_shows_after_expiry() -> None:
    answers = [WarehouseBackends(ducklake=_DUCKLAKE), WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake())]
    with patch(_VIEWS, side_effect=answers) as read, patch.object(backends_module.time, "monotonic") as clock:
        clock.return_value = 1000.0
        assert second_import_target_for(ORG) is False
        assert second_import_target_for(ORG) is False
        assert read.call_count == 1
        clock.return_value = 1000.0 + backends_module.BACKENDS_CACHE_TTL_SECONDS + 1
        assert second_import_target_for(ORG) is True
        assert read.call_count == 2


def test_a_failed_read_is_not_known_and_is_not_retried_at_once() -> None:
    with patch(_VIEWS, side_effect=RuntimeError("hogtower is down")) as read:
        assert backends_for(ORG) is None
        assert second_import_target_for(ORG) is None
        assert read.call_count == 1


def test_a_warehouse_read_primes_the_cache_so_the_status_page_does_not_wait_for_expiry() -> None:
    backends_module.remember_backends(ORG, WarehouseBackends(ducklake=_DUCKLAKE, hoglake=_hoglake()))

    with patch(_VIEWS, new=MagicMock(side_effect=AssertionError)):
        assert second_import_target_for(ORG) is True


@pytest.mark.parametrize(
    "flag, has_warehouse, second_target, expected, backends_read",
    [
        (True, True, None, True, False),
        (True, False, False, True, False),
        (False, True, True, True, True),
        (None, True, True, True, True),
        (False, True, False, False, True),
        (None, True, False, False, True),
        (False, True, None, False, True),
        # No source answered, so the trigger starts nothing.
        (None, True, None, None, True),
        # The trigger runs for every organization. One without the managed warehouse never causes a control-plane read.
        (False, False, True, False, False),
        (None, False, True, None, False),
        (False, None, True, False, False),
    ],
)
def test_the_trigger_starts_a_second_run_when_either_source_says_so(
    flag: bool | None,
    has_warehouse: bool | None,
    second_target: bool | None,
    expected: bool | None,
    backends_read: bool,
) -> None:
    with (
        patch.object(access, "data_imports_gigahog_shadow_flag", return_value=flag) as read_flag,
        patch.object(access, "data_imports_registration_allowed", return_value=has_warehouse),
        patch.object(access, "second_import_target_for", return_value=second_target) as read_backends,
    ):
        assert access.data_imports_gigahog_shadow_enabled(ORG) is expected

    assert read_flag.call_args.kwargs == {"only_evaluate_locally": True}
    assert read_backends.called is backends_read
