import re
import json
import base64
import hashlib
from pathlib import Path
from types import ModuleType

import pytest
from unittest.mock import MagicMock


@pytest.fixture
def identity() -> ModuleType:
    pytest.importorskip("snowflake.connector")
    import warehouse_destinations_snowflake_identity

    return warehouse_destinations_snowflake_identity


@pytest.mark.parametrize(
    "event,subject_matches",
    [("pull_request", True), ("workflow_dispatch", True), ("pull_request", False), ("workflow_dispatch", False)],
)
def test_bootstrap_uses_only_the_configured_subject(
    identity: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    event: str,
    subject_matches: bool,
) -> None:
    audience = "https://example-ci.snowflakecomputing.com"
    subject = "repo:example/warehouse:environment:snowflake-ci%3Atests"
    claims = {
        "iss": "https://token.actions.githubusercontent.com",
        "aud": audience,
        "sub": subject,
        "workflow_ref": "PostHog/posthog/.github/workflows/ci-warehouse-destinations.yml@refs/heads/example",
        "repository": "PostHog/posthog",
        "environment": "warehouse-destinations-snowflake-ci",
        "event_name": event,
        "unselected_claim": "fake-unselected-value",
    }
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    token = f"header.{payload}.signature"
    response = MagicMock()
    response.json.return_value = {"value": token}
    get = MagicMock(return_value=response)
    connect = MagicMock()
    monkeypatch.setattr(identity.requests, "get", get)
    monkeypatch.setattr(identity.snowflake.connector, "connect", connect)
    for name, value in {
        "SNOWFLAKE_ACCOUNT": "example-ci",
        "SNOWFLAKE_WAREHOUSE": "EXAMPLE_WH",
        "GITHUB_EVENT_NAME": event,
        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.com/oidc?api-version=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "fake-request-credential",
        "SNOWFLAKE_OIDC_PR_SUBJECT": subject if event == "pull_request" and subject_matches else "other-pr-subject",
        "SNOWFLAKE_OIDC_MANUAL_SUBJECT": subject if event == "workflow_dispatch" and subject_matches else "",
    }.items():
        monkeypatch.setenv(name, value)

    if subject_matches:
        identity.connect_bootstrap()
        assert connect.call_args.kwargs["token"] == token
        assert connect.call_args.kwargs["authenticator"] == "WORKLOAD_IDENTITY"
        assert connect.call_args.kwargs["workload_identity_provider"] == "OIDC"
    else:
        with pytest.raises(ValueError, match="reported OIDC subject"):
            identity.connect_bootstrap()
        connect.assert_not_called()
    assert get.call_args.kwargs["params"] == {"audience": audience}
    output = capsys.readouterr().out
    assert f"::add-mask::{token}\n" in output
    assert token not in output.replace(f"::add-mask::{token}\n", "")
    assert "fake-request-credential" not in output
    notice_prefix = "::notice title=GitHub OIDC claims::"
    if subject_matches:
        assert notice_prefix not in output
    else:
        notice = next(
            line.removeprefix(notice_prefix) for line in output.splitlines() if line.startswith(notice_prefix)
        )
        assert "%253A" in notice
        assert json.loads(notice.replace("%25", "%")) == {
            "iss": claims["iss"],
            "sub": subject,
            "event_name": event,
            "workflow_ref": claims["workflow_ref"],
            "job_workflow_ref": None,
            "repository": claims["repository"],
            "environment": claims["environment"],
            "audience_matches": True,
        }


@pytest.mark.parametrize("mint_outcome", ["minted", "lost-create-response", "unconfirmed-expiry"])
def test_mint_and_cleanup_use_one_run_user(
    identity: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    mint_outcome: str,
) -> None:
    from cryptography.hazmat.primitives import serialization
    from snowflake.connector.errors import OperationalError

    state = tmp_path / "warehouse-destinations-snowflake"
    connection = MagicMock()
    cursor = connection.__enter__.return_value.cursor.return_value.__enter__.return_value
    connect = MagicMock(return_value=connection)
    monkeypatch.setattr(identity, "connect_bootstrap", connect)

    if mint_outcome == "lost-create-response":
        cursor.execute.side_effect = OperationalError("lost the response")
        with pytest.raises(OperationalError):
            identity.mint(state, "123", "2")
    elif mint_outcome == "unconfirmed-expiry":
        cursor.fetchone.return_value = None
        with pytest.raises(ValueError, match="did not confirm the expiring run user"):
            identity.mint(state, "123", "2")
    else:
        cursor.fetchone.side_effect = lambda: (cursor.execute.call_args.args[1][0],)
        identity.mint(state, "123", "2")

    mint_sql, (username, public_key, cleanup_hash) = cursor.execute.call_args.args
    assert mint_sql == "CALL WAREHOUSE_DESTINATIONS_CI.ADMIN.MINT_RUN_USER(?, ?, ?)"
    assert re.fullmatch(r"WAREHOUSE_DESTINATIONS_CI_RUN_123_2_[A-F0-9]{32}", username)
    cleanup_token = (state / "cleanup_token").read_text()
    assert cleanup_hash == hashlib.sha256(cleanup_token.encode()).hexdigest()
    if mint_outcome == "minted":
        pem = (state / "private_key.pem").read_bytes()
        private_key = serialization.load_pem_private_key(pem, password=None)
        assert private_key.public_key() == serialization.load_der_public_key(base64.b64decode(public_key))
        output = capsys.readouterr().out.splitlines()
        assert all(f"::add-mask::{line}" in output for line in pem.decode().splitlines())
    else:
        assert not (state / "private_key.pem").exists()

    cursor.execute.side_effect = None
    cursor.fetchone.side_effect = None
    cursor.fetchone.return_value = (1,)
    sweep = mint_outcome == "lost-create-response"
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch" if sweep else "pull_request")
    monkeypatch.setattr("sys.argv", ["identity.py", "drop"])
    assert identity.main() == 0
    assert not (state / "private_key.pem").exists()
    cursor.execute.assert_called_with(
        "CALL WAREHOUSE_DESTINATIONS_CI.ADMIN.DROP_RUN_USERS(?, ?, ?)", (username, cleanup_token, sweep)
    )


def test_cleanup_skips_when_mint_never_reached_snowflake(
    identity: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    connect = MagicMock()
    monkeypatch.setattr(identity, "connect_bootstrap", connect)
    identity.drop(tmp_path / "no-state", sweep=False)
    connect.assert_not_called()


def test_failed_drop_discards_the_private_key(
    identity: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from snowflake.connector.errors import OperationalError

    state = tmp_path / "warehouse-destinations-snowflake"
    state.mkdir()
    (state / "username").write_text("fake-run-user")
    (state / "cleanup_token").write_text("fake-cleanup-token")
    key = state / "private_key.pem"
    key.write_text("fake-private-key")
    monkeypatch.setattr(
        identity, "connect_bootstrap", MagicMock(side_effect=OperationalError("sensitive connection detail", errno=1))
    )
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "pull_request")
    monkeypatch.setattr("sys.argv", ["identity.py", "drop"])

    assert identity.main() == 1
    assert not key.exists()
    output = capsys.readouterr().out
    assert "error code 1" in output
    assert "sensitive connection detail" not in output
