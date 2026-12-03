from argparse import ArgumentParser

from django.core.management.base import BaseCommand, CommandError

from products.ai_observability.backend.facade.clustering import cleanup_retired_evaluation_jobs


class Command(BaseCommand):
    help = "Delete evaluation clustering jobs after the schedules and workflows have drained."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--batch-size", type=int, default=1000)
        parser.add_argument("--dry-run", action="store_true", help="Count the jobs that would be deleted.")

    def handle(self, *args, **options) -> None:
        if options["batch_size"] < 1:
            raise CommandError("--batch-size must be positive")

        count = cleanup_retired_evaluation_jobs(batch_size=options["batch_size"], dry_run=options["dry_run"])
        if options["dry_run"]:
            self.stdout.write(f"{count} evaluation clustering jobs to delete")
        else:
            self.stdout.write(f"Deleted {count} evaluation clustering jobs")
