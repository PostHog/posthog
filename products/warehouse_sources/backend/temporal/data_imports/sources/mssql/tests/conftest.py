import pytest

_MSSQL_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.mssql.mssql"


@pytest.fixture(autouse=True)
def _connections_without_a_socket(mocker):
    """These tests stand a mock in for the connection, which has no socket and no catalog."""
    mocker.patch(f"{_MSSQL_MODULE}.restart_deadline")
    mocker.patch(f"{_MSSQL_MODULE}.lift_size_limits")
    mocker.patch(f"{_MSSQL_MODULE}.close_connection", side_effect=lambda connection: connection.close())
    # The catalog probe for masked and encrypted columns needs a server that answers it.
    mocker.patch(f"{_MSSQL_MODULE}._columns_read_as_stored", return_value=frozenset())
