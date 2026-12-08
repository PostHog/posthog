import csv
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db import connection

from posthog.session.activity import session_public_id
from posthog.session.keys import COOKIE_KEY_LENGTH, STORED_KEY_LENGTH


class Command(BaseCommand):
    help = (
        "Replace each session key that the django_session table still holds as the cookie value with "
        "its digest. Users stay signed in. Run it after every web pod runs the code that reads "
        "digests, because older code cannot find a converted row. Safe to run again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Count the rows, change nothing.")
        parser.add_argument("--batch-size", type=int, default=1000, help="Rows per committed update.")
        parser.add_argument(
            "--id-map",
            type=Path,
            help=(
                "Write a CSV of user_id, old_public_id, new_public_id for each converted row. The "
                "public id of a session changes with its key, and the activity log holds the old one."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if options["dry_run"]:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM django_session WHERE length(session_key) = %s", [COOKIE_KEY_LENGTH]
                )
                self.stdout.write(f"{cursor.fetchone()[0]} session rows hold the cookie key")
            return
        id_map: Path | None = options["id_map"]
        if id_map is None:
            total = self._convert(options["batch_size"], None)
        else:
            with id_map.open("w", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(["user_id", "old_public_id", "new_public_id"])
                total = self._convert(options["batch_size"], writer)
        self.stdout.write(f"hashed the key of {total} session rows")

    def _convert(self, batch_size: int, writer: Any) -> int:
        total = 0
        with connection.cursor() as cursor:
            while True:
                # Each statement commits on its own, so row locks last for one batch only.
                # The new value must equal posthog.session.keys.hashed_session_key.
                cursor.execute(
                    """
                    WITH batch AS (
                        SELECT session_key FROM django_session WHERE length(session_key) = %s LIMIT %s
                    )
                    UPDATE django_session AS s
                    SET session_key = left(encode(sha256(convert_to(s.session_key, 'UTF8')), 'hex'), %s)
                    FROM batch
                    WHERE s.session_key = batch.session_key
                    RETURNING s.user_id, batch.session_key, s.session_key
                    """,
                    [COOKIE_KEY_LENGTH, batch_size, STORED_KEY_LENGTH],
                )
                rows = cursor.fetchall()
                if not rows:
                    return total
                total += len(rows)
                if writer is not None:
                    writer.writerows(
                        [user_id, session_public_id(old_key), session_public_id(new_key)]
                        for user_id, old_key, new_key in rows
                    )
