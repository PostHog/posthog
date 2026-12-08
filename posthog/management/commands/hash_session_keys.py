from django.core.management.base import BaseCommand
from django.db import connection

from posthog.session.keys import COOKIE_KEY_LENGTH, STORED_KEY_LENGTH


class Command(BaseCommand):
    help = (
        "Replace each session key that the django_session table still holds as the cookie value with "
        "its hash. Users stay signed in. Run it after every web pod runs the code that reads hashed "
        "keys, because older code cannot find a converted row. Safe to run again."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count the rows, change nothing.")

    def handle(self, *args, **options):
        with connection.cursor() as cursor:
            if options["dry_run"]:
                cursor.execute(
                    "SELECT count(*) FROM django_session WHERE length(session_key) = %s", [COOKIE_KEY_LENGTH]
                )
                self.stdout.write(f"{cursor.fetchone()[0]} session rows hold the cookie key")
                return
            # Must give the same value as posthog.session.keys.hashed_session_key.
            cursor.execute(
                """
                UPDATE django_session
                SET session_key = left(encode(sha256(convert_to(session_key, 'UTF8')), 'hex'), %s)
                WHERE length(session_key) = %s
                """,
                [STORED_KEY_LENGTH, COOKIE_KEY_LENGTH],
            )
            self.stdout.write(f"hashed the key of {cursor.rowcount} session rows")
