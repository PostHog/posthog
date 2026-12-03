#!/usr/bin/env python3
"""Drop the Snowflake databases that the warehouse destination tests leave behind.

Each test creates a database named `test_batch_exports_<uuid>` and drops it at teardown.
In CI the name is `test_batch_exports_<GITHUB_RUN_ID>_<uuid>`, so `--run-id` drops only what one run created.
A cancelled job skips teardown, so the nightly run also passes `--older-than-hours` to sweep the leftovers.

Reads the key-pair credentials from SNOWFLAKE_ACCOUNT, SNOWFLAKE_USERNAME, SNOWFLAKE_WAREHOUSE, SNOWFLAKE_ROLE,
SNOWFLAKE_PRIVATE_KEY and SNOWFLAKE_PRIVATE_KEY_PASSPHRASE.
"""

from __future__ import annotations

import os
import re
import sys
import argparse
import datetime as dt
from collections.abc import Iterable

DATABASE_PREFIX = "test_batch_exports_"
CI_DATABASE_NAME = re.compile(
    rf"{DATABASE_PREFIX}(?P<run_id>[0-9]+)_[0-9a-f]{{8}}-(?:[0-9a-f]{{4}}-){{3}}[0-9a-f]{{12}}",
    re.IGNORECASE | re.ASCII,
)
REQUIRED_ENV_VARS = (
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_USERNAME",
    "SNOWFLAKE_WAREHOUSE",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_PRIVATE_KEY",
)


def databases_to_drop(
    databases: Iterable[tuple[str, dt.datetime]],
    *,
    run_id: str | None,
    older_than: dt.timedelta | None,
    now: dt.datetime,
) -> list[str]:
    """Pick CI databases that belong to `run_id` or are older than `older_than`."""
    selected = []
    for name, created_on in databases:
        match = CI_DATABASE_NAME.fullmatch(name)
        if match is None:
            continue
        if match["run_id"] == run_id or (older_than is not None and now - created_on > older_than):
            selected.append(name)
    return selected


def _report(line: str) -> None:
    sys.stdout.write(f"{line}\n")


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _connect():
    import snowflake.connector
    from cryptography.hazmat.primitives import serialization

    passphrase = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE") or None
    private_key = serialization.load_pem_private_key(
        os.environ["SNOWFLAKE_PRIVATE_KEY"].encode(),
        password=passphrase.encode() if passphrase else None,
    )
    return snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USERNAME"],
        warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
        role=os.environ["SNOWFLAKE_ROLE"],
        private_key=private_key,
        login_timeout=30,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", help="drop the databases this GitHub Actions run created")
    parser.add_argument("--older-than-hours", type=float, help="also drop any CI test database older than this")
    args = parser.parse_args(argv)
    if not args.run_id and args.older_than_hours is None:
        parser.error("pass --run-id, --older-than-hours, or both")

    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        _report(f"::error::Cannot clean up Snowflake test databases, these variables are not set: {', '.join(missing)}")
        return 1

    from snowflake.connector import DictCursor

    with _connect() as connection:
        connection.telemetry_enabled = False
        cursor = connection.cursor(DictCursor)
        cursor.execute('SELECT CURRENT_ROLE() AS "role"')
        if cursor.fetchone()["role"] != os.environ["SNOWFLAKE_ROLE"]:
            _report("::error::Snowflake cleanup did not connect with the configured role")
            return 1

        # `_` is a LIKE wildcard, so databases_to_drop must verify the full name.
        cursor.execute(f"SHOW DATABASES LIKE '{DATABASE_PREFIX}%'")
        rows = [(row["name"], row["created_on"]) for row in cursor.fetchall()]
        names = databases_to_drop(
            rows,
            run_id=args.run_id,
            older_than=dt.timedelta(hours=args.older_than_hours) if args.older_than_hours is not None else None,
            now=dt.datetime.now(dt.UTC),
        )
        failed = 0
        for name in names:
            try:
                cursor.execute(f"DROP DATABASE IF EXISTS {quote_identifier(name)} CASCADE")
                _report(f"Dropped {name}")
            except Exception as error:
                failed += 1
                _report(f"::warning::Could not drop {name}: {type(error).__name__}")

    _report(f"Dropped {len(names) - failed} of {len(names)} test databases ({len(rows)} matched the prefix)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
