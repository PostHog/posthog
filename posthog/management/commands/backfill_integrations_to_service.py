import math
from contextlib import ExitStack

from django.core.management.base import BaseCommand, CommandError

from posthog.integrations.mirror.backfill import DEFAULT_ROWS_PER_SECOND, BackfillSummary, backfill


class Command(BaseCommand):
    """Copies the integration rows of the enrolled teams to the credentials service.

    The command only enqueues Celery tasks, because the pod that runs it has no signing key. A second run
    sends the same rows again, and the service answers `unchanged` for each row that did not change.
    """

    help = "Enqueue the mirror of the integration rows of the teams enrolled in the dual write, with origin backfill."

    def add_arguments(self, parser):
        parser.add_argument(
            "--kind", action="append", required=True, help="Integration kind to backfill. Repeat for more kinds."
        )
        parser.add_argument(
            "--team", action="append", type=int, dest="teams", help="Backfill only this team. Repeat for more teams."
        )
        parser.add_argument(
            "--rows-per-second",
            type=float,
            default=DEFAULT_ROWS_PER_SECOND,
            help=f"Most rows to enqueue per second (default {DEFAULT_ROWS_PER_SECOND:g})",
        )
        parser.add_argument("--dry-run", action="store_true", help="Count the rows without enqueuing tasks")
        parser.add_argument(
            "--unreadable-csv",
            help="Write team_id, legacy_id, kind and the key names of rows with unreadable secrets to this CSV file",
        )

    def handle(self, *args, **options):
        rows_per_second = options["rows_per_second"]
        if not math.isfinite(rows_per_second) or rows_per_second <= 0:
            raise CommandError("--rows-per-second must be a finite number greater than 0")
        with ExitStack() as stack:
            unreadable_csv = None
            if options["unreadable_csv"]:
                unreadable_csv = stack.enter_context(open(options["unreadable_csv"], "w", newline=""))
            summary = backfill(
                kinds=options["kind"],
                team_ids=options["teams"],
                rows_per_second=rows_per_second,
                dry_run=options["dry_run"],
                unreadable_csv=unreadable_csv,
            )
        self._report(summary, options["unreadable_csv"])

    def _report(self, summary: BackfillSummary, unreadable_csv: str | None) -> None:
        verb = "would enqueue" if summary.dry_run else "enqueued"
        for kind, counts in summary.kinds.items():
            line = (
                f"{kind}: scanned {counts.scanned}, {verb} {counts.enqueued} rows in {counts.tasks} tasks, "
                f"skipped {counts.skipped} (team not enrolled)"
            )
            if unreadable_csv:
                line += f", {counts.unreadable} with unreadable keys"
            if counts.unchecked:
                line += f", {counts.unchecked} not checked (flag evaluation failed)"
            self.stdout.write(line)
        self.stdout.write(f"Total: {verb} {summary.enqueued} rows, skipped {summary.skipped} rows")
        if unreadable_csv:
            self.stdout.write(f"Rows with unreadable keys: {unreadable_csv}")
        if summary.unchecked:
            raise CommandError(
                f"The rollout flag evaluation failed for the teams of {summary.unchecked} rows, so they were not "
                "enqueued. Run the command again: the rows that were sent come back unchanged."
            )
