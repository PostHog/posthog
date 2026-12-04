import os
import re
import sys
import json
import base64
import hashlib
import secrets
import argparse
from pathlib import Path
from uuid import uuid4

import requests
import snowflake.connector
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from snowflake.connector import SnowflakeConnection
from snowflake.connector.errors import Error as SnowflakeError

BOOTSTRAP_USER = "WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP"
BOOTSTRAP_ROLE = "WAREHOUSE_DESTINATIONS_CI_BOOTSTRAP_ROLE"
ISSUER = "https://token.actions.githubusercontent.com"
WORKFLOW = "PostHog/posthog/.github/workflows/ci-warehouse-destinations.yml"
ENVIRONMENT = "warehouse-destinations-snowflake-ci"


def report(message: str) -> None:
    sys.stdout.write(f"{message}\n")
    sys.stdout.flush()


def github_token(audience: str) -> str:
    response = requests.get(
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"],
        headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"},
        params={"audience": audience},
        timeout=30,
        allow_redirects=False,
    )
    response.raise_for_status()
    token = response.json().get("value", "")
    if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+){2}", token):
        raise ValueError("GitHub did not return an OIDC token")
    report(f"::add-mask::{token}")
    return token


def check_claims(token: str, audience: str, event: str, subject: str) -> None:
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    audience_matches = claims.get("aud") == audience
    workflow_ref = claims.get("workflow_ref")
    if (
        claims.get("iss") != ISSUER
        or not audience_matches
        or claims.get("repository") != "PostHog/posthog"
        or claims.get("environment") != ENVIRONMENT
        or claims.get("event_name") != event
        or not isinstance(workflow_ref, str)
        or not workflow_ref.startswith(f"{WORKFLOW}@")
    ):
        raise ValueError("The GitHub OIDC claims do not match this job")
    if not subject or claims.get("sub") != subject:
        keys = ("iss", "sub", "event_name", "workflow_ref", "job_workflow_ref", "repository", "environment")
        selected_claims = {key: claims.get(key) for key in keys}
        selected_claims["audience_matches"] = audience_matches
        notice = json.dumps(selected_claims).replace("%", "%25")
        report(f"::notice title=GitHub OIDC claims::{notice}")
        raise ValueError("Check the reported OIDC subject against the GitHub variable and Snowflake identity")


def connect_bootstrap() -> SnowflakeConnection:
    account = os.environ.get("SNOWFLAKE_ACCOUNT", "")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+(?:\.[a-zA-Z0-9_-]+)*", account):
        raise ValueError("Set the Snowflake account variable to its connector account identifier")
    warehouse = os.environ["SNOWFLAKE_WAREHOUSE"]
    if not warehouse:
        raise ValueError("Set the Snowflake warehouse variable to the capped CI warehouse")
    event = os.environ["GITHUB_EVENT_NAME"]
    subject_var = {
        "pull_request": "SNOWFLAKE_OIDC_PR_SUBJECT",
        "workflow_dispatch": "SNOWFLAKE_OIDC_MANUAL_SUBJECT",
    }[event]
    audience = f"https://{account.lower()}.snowflakecomputing.com"
    token = github_token(audience)
    check_claims(token, audience, event, os.environ.get(subject_var, ""))
    return snowflake.connector.connect(
        account=account,
        user=BOOTSTRAP_USER,
        role=BOOTSTRAP_ROLE,
        warehouse=warehouse,
        authenticator="WORKLOAD_IDENTITY",
        workload_identity_provider="OIDC",
        token=token,
        paramstyle="qmark",
        login_timeout=30,
        session_parameters={"CLIENT_TELEMETRY_ENABLED": False},
    )


def mint(state: Path, run_id: str, attempt: str) -> None:
    if not re.fullmatch(r"[0-9]{1,20}", run_id) or not re.fullmatch(r"[0-9]{1,10}", attempt):
        raise ValueError("Invalid GitHub run ID or attempt")
    username = f"WAREHOUSE_DESTINATIONS_CI_RUN_{run_id}_{attempt}_{uuid4().hex.upper()}"
    cleanup_token = secrets.token_hex(32)
    cleanup_hash = hashlib.sha256(cleanup_token.encode("ascii")).hexdigest()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_key = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )

    for line in (username, cleanup_token, *private_key.decode("ascii").splitlines()):
        report(f"::add-mask::{line}")
    with connect_bootstrap() as connection, connection.cursor() as cursor:
        # Record the name before CREATE so teardown can recover after a lost SQL response.
        state.mkdir(mode=0o700)
        (state / "username").write_text(username, encoding="ascii")
        (state / "cleanup_token").write_text(cleanup_token, encoding="ascii")
        cursor.execute(
            "CALL WAREHOUSE_DESTINATIONS_CI.ADMIN.MINT_RUN_USER(?, ?, ?)",
            (username, base64.b64encode(public_key).decode("ascii"), cleanup_hash),
        )
        if cursor.fetchone() != (username,):
            raise ValueError("Snowflake did not confirm the expiring run user")
        # A failed mint leaves the name and cleanup token for teardown, with no test key.
        (state / "private_key.pem").write_bytes(private_key)


def drop(state: Path, *, sweep: bool) -> None:
    username_file = state / "username"
    cleanup_file = state / "cleanup_token"
    if not cleanup_file.is_file():
        return
    username = username_file.read_text(encoding="ascii")
    cleanup_token = cleanup_file.read_text(encoding="ascii")
    with connect_bootstrap() as connection, connection.cursor() as cursor:
        cursor.execute("CALL WAREHOUSE_DESTINATIONS_CI.ADMIN.DROP_RUN_USERS(?, ?, ?)", (username, cleanup_token, sweep))
        if row := cursor.fetchone():
            report(f"Dropped {int(row[0])} Snowflake run users")


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage the Snowflake CI run user")
    parser.add_argument("action", choices=("mint", "drop"))
    args = parser.parse_args()
    state = Path(os.environ["RUNNER_TEMP"]) / "warehouse-destinations-snowflake"
    try:
        if args.action == "mint":
            mint(state, os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"])
        else:
            (state / "private_key.pem").unlink(missing_ok=True)
            drop(state, sweep=os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch")
    except SnowflakeError as error:
        report(f"::error::Snowflake run user {args.action} failed (error code {error.errno})")
        return 1
    except requests.RequestException:
        report("::error::The GitHub OIDC request failed. Check the job's id-token permission.")
        return 1
    except KeyError as error:
        report(f"::error::Snowflake run user {args.action} needs {error.args[0]}")
        return 1
    except ValueError as error:
        report(f"::error::Snowflake run user {args.action} failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
