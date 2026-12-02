import pytest

from products.warehouse_sources.sources.revolut_business.revolut_business import SANDBOX_EXPENSES_ERROR
from products.warehouse_sources.sources.revolut_business.source import RevolutBusinessSource


@pytest.mark.parametrize(
    "environment,expected",
    [
        ("production", {"expenses": None, "transactions": None}),
        ("sandbox", {"expenses": SANDBOX_EXPENSES_ERROR, "transactions": None}),
    ],
)
def test_expenses_are_unavailable_in_sandbox(environment: str, expected: dict[str, str | None]) -> None:
    source = RevolutBusinessSource()
    config = source.parse_config({"api_key": "test-api-key", "environment": environment})

    assert source.get_endpoint_permissions(config, team_id=1, endpoints=["expenses", "transactions"]) == expected
