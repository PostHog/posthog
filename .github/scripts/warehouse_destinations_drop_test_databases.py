#!/usr/bin/env python3
"""Drop the Snowflake objects that the warehouse destination tests leave behind.

In CI, database names contain a run ID and a UUID. Temporary users and roles use the same ID and UUID.
Cleanup checks the name and owner of each object. The nightly run also removes old objects from cancelled jobs.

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

TEST_OBJECT_PREFIX = "test_batch_exports_"
CI_NAME_PREFIX = rf"{TEST_OBJECT_PREFIX}(?P<run_id>[0-9]+)_"
CI_OBJECT_NAMES = {
    "DATABASE": re.compile(
        rf"{CI_NAME_PREFIX}[0-9a-f]{{8}}-(?:[0-9a-f]{{4}}-){{3}}[0-9a-f]{{12}}", re.IGNORECASE | re.ASCII
    ),
    "USER": re.compile(rf"{CI_NAME_PREFIX}[0-9a-f]{{32}}_USER", re.IGNORECASE | re.ASCII),
    "ROLE": re.compile(rf"{CI_NAME_PREFIX}[0-9a-f]{{32}}_ROLE", re.IGNORECASE | re.ASCII),
}
REQUIRED_ENV_VARS = (
    "SNOWFLAKE_ACCOUNT",
    "SNOWFLAKE_USERNAME",
    "SNOWFLAKE_WAREHOUSE",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_PRIVATE_KEY",
)


def objects_to_drop(
    objects: Iterable[tuple[str, dt.datetime, str | None]],
    *,
    object_type: str,
    owner_role: str,
    run_id: str | None,
    older_than: dt.timedelta | None,
    now: dt.datetime,
) -> list[str]:
    selected = []
    pattern = CI_OBJECT_NAMES[object_type]
    for name, created_on, owner in objects:
        match = pattern.fullmatch(name)
        if match is None or owner != owner_role:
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
    parser.add_argument("--run-id", help="drop the test objects this GitHub Actions run created")
    parser.add_argument("--older-than-hours", type=float, help="also drop CI test objects older than this")
    args = parser.parse_args(argv)
    if not args.run_id and args.older_than_hours is None:
        parser.error("pass --run-id, --older-than-hours, or both")

    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        _report(f"::error::Cannot clean up Snowflake test databases, these variables are not set: {', '.join(missing)}")
        return 1

    from snowflake.connector import DictCursor

    role = os.environ["SNOWFLAKE_ROLE"]
    now = dt.datetime.now(dt.UTC)
    older_than = dt.timedelta(hours=args.older_than_hours) if args.older_than_hours is not None else None
    failed = False
    with _connect() as connection:
        connection.telemetry_enabled = False
        cursor = connection.cursor(DictCursor)
        cursor.execute('SELECT CURRENT_ROLE() AS "role"')
        if cursor.fetchone()["role"] != role:
            _report("::error::Snowflake cleanup did not connect with the configured role")
            return 1

        for object_type in CI_OBJECT_NAMES:
            # LIKE treats `_` as a wildcard. Check each full name and owner before issuing DROP.
            try:
                cursor.execute(f"SHOW {object_type}S LIKE '{TEST_OBJECT_PREFIX}%'")
                rows = [(row["name"], row["created_on"], row.get("owner")) for row in cursor.fetchall()]
            except Exception as error:
                failed = True
                _report(f"::warning::Could not list Snowflake {object_type} objects: {type(error).__name__}")
                continue

            names = objects_to_drop(
                rows, object_type=object_type, owner_role=role, run_id=args.run_id, older_than=older_than, now=now
            )
            suffix = " CASCADE" if object_type == "DATABASE" else ""
            dropped = 0
            for name in names:
                try:
                    cursor.execute(f"DROP {object_type} IF EXISTS {quote_identifier(name)}{suffix}")
                    _report(f"Dropped {name}")
                    dropped += 1
                except Exception as error:
                    failed = True
                    _report(f"::warning::Could not drop {name}: {type(error).__name__}")
            _report(f"Dropped {dropped} of {len(names)} Snowflake {object_type} test objects")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
