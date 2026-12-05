from types import SimpleNamespace

import pytest
from unittest.mock import Mock

from posthog import conftest


@pytest.mark.parametrize("keepdb,expected_calls", [(False, 3), (True, 2)])
def test_sqlx_does_not_receive_snowflake_credentials(
    monkeypatch: pytest.MonkeyPatch, keepdb: bool, expected_calls: int
) -> None:
    database = {"NAME": "test_posthog", "USER": "user", "PASSWORD": "pass", "HOST": "localhost", "PORT": 5432}
    monkeypatch.setattr(conftest, "settings", SimpleNamespace(DATABASES={"default": database}))
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", "example-key")
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE", "example-passphrase")
    monkeypatch.setenv("ENCRYPTION_SALT_KEYS", "example-encryption-key")
    monkeypatch.setenv("RUST_LOG", "info")

    run = Mock()
    monkeypatch.setattr(conftest.subprocess, "run", run)
    conftest.run_persons_sqlx_migrations(keepdb=keepdb)

    assert run.call_count == expected_calls
    for call in run.call_args_list:
        env = call.kwargs["env"]
        assert not any(name.startswith("SNOWFLAKE_") for name in env)
        assert "ENCRYPTION_SALT_KEYS" not in env
        assert env["RUST_LOG"] == "info"
        assert env["DATABASE_URL"] == "postgres://user:pass@localhost:5432/test_posthog_persons"
