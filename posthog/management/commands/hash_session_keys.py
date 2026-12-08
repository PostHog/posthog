from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db import connection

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

    def handle(self, *args: Any, **options: Any) -> None:
        with connection.cursor() as cursor:
            if options["dry_run"]:
                cursor.execute(
                    "SELECT count(*) FROM django_session WHERE length(session_key) = %s", [COOKIE_KEY_LENGTH]
                )
                self.stdout.write(f"{cursor.fetchone()[0]} session rows hold the cookie key")
                return
            total = 0
            while True:
                # Each statement commits on its own, so row locks last for one batch only.
                # The value must equal posthog.session.keys.hashed_session_key.
                cursor.execute(
                    """
                    UPDATE django_session
                    SET session_key = left(encode(sha256(convert_to(session_key, 'UTF8')), 'hex'), %s)
                    WHERE session_key IN (
                        SELECT session_key FROM django_session WHERE length(session_key) = %s LIMIT %s
                    )
                    """,
                    [STORED_KEY_LENGTH, COOKIE_KEY_LENGTH, options["batch_size"]],
                )
                if cursor.rowcount <= 0:
                    break
                total += cursor.rowcount
            self.stdout.write(f"hashed the key of {total} session rows")
