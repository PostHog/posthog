from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.management.backfill import add_backfill_arguments, backfill_options, report_backfill


class Command(BaseCommand):
    help = (
        "Write each task's current run settings to Task.options, from its latest run. "
        "Safe to rerun, and resumable with --after."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        add_backfill_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        report_backfill(
            self.stdout, tasks_facade.backfill_task_options(**backfill_options(options)), dry_run=options["dry_run"]
        )
