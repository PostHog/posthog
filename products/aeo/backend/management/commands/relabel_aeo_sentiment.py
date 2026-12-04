import datetime as dt
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from products.aeo.backend.sentiment_relabel import DEFAULT_BATCH_SIZE, clear_sentiment


def _day(value: str) -> dt.datetime:
    try:
        return dt.datetime.combine(dt.date.fromisoformat(value), dt.time(), tzinfo=dt.UTC)
    except ValueError as error:
        raise CommandError(f"Not a date: {value!r}. Use YYYY-MM-DD.") from error


class Command(BaseCommand):
    help = (
        "Clear a team's brand sentiment labels in the sentiment run's 30-day backlog window, so the next sentiment "
        "runs score them again with the current labeler. Resumable: run it again after a stop."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, required=True)
        parser.add_argument(
            "--since",
            type=_day,
            help="First day to clear, YYYY-MM-DD in UTC. The start of the backlog window when left out.",
        )
        parser.add_argument(
            "--until", type=_day, help="Day to stop before, YYYY-MM-DD in UTC. Up to now when left out."
        )
        parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
        parser.add_argument(
            "--dry-run", action="store_true", help="Count the labels that would be cleared and clear none."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run: bool = options["dry_run"]
        result = clear_sentiment(
            options["team_id"],
            since=options["since"],
            until=options["until"],
            batch_size=options["batch_size"],
            dry_run=dry_run,
        )
        verb = "would be cleared" if dry_run else "cleared"
        self.stdout.write(
            f"team {options['team_id']}: {result.checks} check labels and {result.brand_rows} brand row labels {verb}"
        )
