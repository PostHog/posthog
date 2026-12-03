from types import SimpleNamespace
from typing import cast

import pytest

from posthog.conftest import _gate_vendor_credential_tests, pytest_runtest_setup

CREDENTIAL_ENV = "FAKE_VENDOR_SECRET_FOR_GATE_TEST"


class _FakeItem:
    def __init__(self, vendor: str | None) -> None:
        kwargs = {"vendor": vendor} if vendor is not None else {}
        self._marker = pytest.mark.requires_vendor_credentials(CREDENTIAL_ENV, **kwargs).mark
        self.stash = pytest.Stash()
        self.keywords: dict[str, object] = {}
        self.added_markers: list[pytest.Mark] = []

    def get_closest_marker(self, name: str) -> pytest.Mark | None:
        return self._marker if name == "requires_vendor_credentials" else None

    def add_marker(self, marker: pytest.MarkDecorator) -> None:
        self.added_markers.append(marker.mark)


def _run_gate(
    monkeypatch: pytest.MonkeyPatch, *, ci: bool, opt_in: str | None, credentials: bool, vendors: list[str | None]
) -> dict[str | None, str]:
    for name, value in (("GITHUB_ACTIONS", "true" if ci else None), ("POSTHOG_VENDOR_CREDENTIAL_TESTS", opt_in)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    if credentials:
        monkeypatch.setenv(CREDENTIAL_ENV, "x")
    else:
        monkeypatch.delenv(CREDENTIAL_ENV, raising=False)

    by_vendor = {vendor: _FakeItem(vendor) for vendor in vendors}
    items = cast(list[pytest.Item], list(by_vendor.values()))
    deselected: list[pytest.Item] = []
    config = SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items)))

    _gate_vendor_credential_tests(cast(pytest.Config, config), items)

    outcomes: dict[str | None, str] = {}
    for vendor, item in by_vendor.items():
        if item not in items:
            assert item in deselected
            outcomes[vendor] = "deselected"
        elif any(marker.name == "skip" for marker in item.added_markers):
            outcomes[vendor] = "skipped"
        else:
            try:
                pytest_runtest_setup(cast(pytest.Item, item))
                outcomes[vendor] = "runs"
            except pytest.fail.Exception as error:
                assert "POSTHOG_VENDOR_CREDENTIAL_TESTS selects this test" in str(error)
                assert CREDENTIAL_ENV in str(error)
                outcomes[vendor] = "fails"
    return outcomes


@pytest.mark.parametrize(
    "ci,opt_in,credentials,snowflake,bigquery,unlabelled",
    [
        # Without the opt-in, behaviour is unchanged: CI deselects, local skips without credentials.
        pytest.param(True, None, True, "deselected", "deselected", "deselected", id="ci-default-creds"),
        pytest.param(True, None, False, "deselected", "deselected", "deselected", id="ci-default-no-creds"),
        pytest.param(False, None, True, "runs", "runs", "runs", id="local-default-creds"),
        pytest.param(False, None, False, "skipped", "skipped", "skipped", id="local-default-no-creds"),
        pytest.param(True, " , ", True, "deselected", "deselected", "deselected", id="ci-empty-opt-in"),
        # With the opt-in, the named vendor is kept, and missing credentials fail rather than skip.
        pytest.param(True, "snowflake", True, "runs", "deselected", "deselected", id="ci-opt-in-creds"),
        pytest.param(True, "snowflake", False, "fails", "deselected", "deselected", id="ci-opt-in-no-creds"),
        pytest.param(False, "snowflake", True, "runs", "runs", "runs", id="local-opt-in-creds"),
        pytest.param(False, "snowflake", False, "fails", "skipped", "skipped", id="local-opt-in-no-creds"),
        pytest.param(True, " Snowflake , bigquery ", True, "runs", "runs", "deselected", id="ci-opt-in-list"),
        pytest.param(True, "snowflake,bigquery", False, "fails", "fails", "deselected", id="ci-opt-in-list-no-creds"),
    ],
)
def test_vendor_credential_gate(
    monkeypatch: pytest.MonkeyPatch,
    ci: bool,
    opt_in: str | None,
    credentials: bool,
    snowflake: str,
    bigquery: str,
    unlabelled: str,
) -> None:
    outcomes = _run_gate(
        monkeypatch, ci=ci, opt_in=opt_in, credentials=credentials, vendors=["snowflake", "bigquery", None]
    )
    assert outcomes == {"snowflake": snowflake, "bigquery": bigquery, None: unlabelled}


@pytest.mark.parametrize("ci", [True, False], ids=["ci", "local"])
def test_vendor_credential_gate_rejects_an_opt_in_that_matches_no_test(
    monkeypatch: pytest.MonkeyPatch, ci: bool
) -> None:
    with pytest.raises(pytest.UsageError, match="databricks"):
        _run_gate(monkeypatch, ci=ci, opt_in="snowflake,databricks", credentials=True, vendors=["snowflake", None])
