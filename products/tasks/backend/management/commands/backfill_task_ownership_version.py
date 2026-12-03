from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.management.backfill import add_backfill_arguments, backfill_options, report_backfill


class Command(BaseCommand):
    help = (
        "Copy the ownership version of handed-off tasks and their runs from state into the "
        "ownership_version columns. Safe to rerun, and resumable with --after."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        add_backfill_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        report_backfill(
            self.stdout,
            tasks_facade.backfill_task_ownership_version(**backfill_options(options)),
            dry_run=options["dry_run"],
        )
