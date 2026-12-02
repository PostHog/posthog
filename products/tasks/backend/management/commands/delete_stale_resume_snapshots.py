from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from products.tasks.backend.facade import api as tasks_facade


class Command(BaseCommand):
    help = (
        "Delete the resume snapshots of tasks that no run has touched for a number of days, and remove them "
        "from the run state. A task keeps all of its snapshots while any of its runs is live or newer than "
        "the cutoff. Lists the snapshots without deleting unless --live-run is passed. Safe to rerun: a snapshot "
        "the provider did not delete stays marked, and the next run tries it again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--older-than-days",
            type=int,
            default=30,
            help="Only tasks whose snapshot runs were all last updated more than N days ago",
        )
        parser.add_argument("--team-id", type=int, metavar="ID", help="Only tasks in this team")
        parser.add_argument("--live-run", action="store_true", help="Delete the snapshots")

    def handle(self, *args: Any, **options: Any) -> None:
        cleanup = tasks_facade.delete_stale_resume_snapshots(
            older_than_days=options["older_than_days"], team_id=options["team_id"], dry_run=not options["live_run"]
        )
        verb = "Deleted" if options["live_run"] else "Would delete"
        self.stdout.write(f"{verb} {cleanup.snapshot_count} snapshots from {cleanup.task_count} tasks")
        if cleanup.failed_snapshot_external_ids:
            raise CommandError(
                "The provider did not delete these snapshots. They stay marked, so run the command again: "
                + ", ".join(cleanup.failed_snapshot_external_ids)
            )
