from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from redis.exceptions import LockError

from products.aeo.backend.check_brands import teams_with_checks
from products.aeo.backend.check_keywords import enrich_check_keywords, keyword_enrich_lock

# A manual backfill of a large team can outlast the task's lock, so it holds its own for longer.
COMMAND_LOCK_SECONDS = 6 * 60 * 60


class Command(BaseCommand):
    help = "Write the keyword rows of keywords whose history was never matched against the stored answers, and of checks that have none. Safe to run again."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, help="Only this team. Every team with checks when left out.")

    def handle(self, *args: Any, **options: Any) -> None:
        team_ids = [options["team_id"]] if options["team_id"] else teams_with_checks()
        for team_id in team_ids:
            lock = keyword_enrich_lock(team_id, timeout=COMMAND_LOCK_SECONDS)
            if not lock.acquire(blocking=False):
                self.stdout.write(f"team {team_id}: skipped, a keyword pass is already running")
                continue
            try:
                result = enrich_check_keywords(team_id)
            finally:
                try:
                    lock.release()
                except LockError:
                    self.stdout.write(f"team {team_id}: the lock expired before the pass ended")
            self.stdout.write(
                f"team {team_id}: {result.new.keywords} keywords matched over {result.new.checks} checks, "
                f"{result.new.rows} rows; {result.unmatched.checks} checks without rows matched, "
                f"{result.unmatched.rows} rows"
            )
