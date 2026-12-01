import math
from contextlib import ExitStack

from django.core.management.base import BaseCommand, CommandError

from posthog.integrations.mirror.backfill import DEFAULT_ROWS_PER_SECOND, BackfillSummary, KindCounts, backfill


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
        parser.add_argument(
            "--after-id",
            type=int,
            default=0,
            help="Read only rows with an id above this one, for every kind. To resume a run that stopped, "
            "pass the last id it printed, with the kind it was on and the kinds after it.",
        )

    def handle(self, *args, **options):
        rows_per_second = options["rows_per_second"]
        if not math.isfinite(rows_per_second) or rows_per_second <= 0:
            raise CommandError("--rows-per-second must be a finite number greater than 0")
        if options["after_id"] < 0:
            raise CommandError("--after-id must not be negative")
        self._summary: BackfillSummary | None = None
        self._after_id: int = options["after_id"]
        with ExitStack() as stack:
            unreadable_csv = None
            if options["unreadable_csv"]:
                unreadable_csv = stack.enter_context(open(options["unreadable_csv"], "w", newline=""))
            try:
                summary = backfill(
                    kinds=options["kind"],
                    team_ids=options["teams"],
                    rows_per_second=rows_per_second,
                    dry_run=options["dry_run"],
                    unreadable_csv=unreadable_csv,
                    after_id=options["after_id"],
                    progress=self._progress,
                )
            except BaseException:
                self._report_interrupted()
                raise
        self._report(summary, options["unreadable_csv"])

    def _progress(self, kind: str, counts: KindCounts, summary: BackfillSummary) -> None:
        self._summary = summary
        verb = "would enqueue" if summary.dry_run else "enqueued"
        self.stdout.write(
            f"{kind}: through id {counts.last_id}, scanned {counts.scanned}, {verb} {counts.enqueued} rows so far"
        )

    def _report_interrupted(self) -> None:
        if self._summary is None:
            self.stderr.write("Stopped before the first page was done. Nothing was enqueued.")
            return
        verb = "would enqueue" if self._summary.dry_run else "enqueued"
        self.stderr.write(
            f"Stopped. The rows up to the last id printed for a kind are done. "
            f"So far: {verb} {self._summary.enqueued} rows, skipped {self._summary.skipped} rows, "
            f"{self._summary.unchecked} not checked."
        )
        kind, counts = next(reversed(self._summary.kinds.items()))
        resume_after = counts.last_id if counts.last_id is not None else self._after_id
        self.stderr.write(
            f"To resume, run again with --kind={kind} and the kinds after it, and --after-id={resume_after}"
        )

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
