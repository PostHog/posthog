from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from posthog.integrations import IntegrationKind
from posthog.integrations.mirror.reconcile import DEFAULT_SETTLE_SECONDS, reconcile_integrations_kind


class Command(BaseCommand):
    help = (
        "Compare the integration rows of one kind with their copies in the credentials service. "
        "The work runs in a Celery task on the integrations queue, because only the worker can sign the requests."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--kind", required=True, choices=sorted(kind.value for kind in IntegrationKind))
        parser.add_argument(
            "--repair",
            action="store_true",
            help="Enqueue mirror tasks for rows that are missing, behind or orphaned in the service.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="With --repair, also replace rows whose version matches but whose content differs.",
        )
        parser.add_argument(
            "--settle-seconds",
            type=int,
            default=DEFAULT_SETTLE_SECONDS,
            help="How long to wait before the second read that confirms each mismatch.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if options["force"] and not options["repair"]:
            raise CommandError("--force needs --repair")
        if options["settle_seconds"] < 0:
            raise CommandError("--settle-seconds must not be negative")
        if not settings.CREDENTIALS_SERVICE_URL:
            raise CommandError("CREDENTIALS_SERVICE_URL is empty, so the task would do nothing")
        result = reconcile_integrations_kind.delay(
            kind=options["kind"],
            repair=options["repair"],
            force=options["force"],
            settle_seconds=options["settle_seconds"],
        )
        self.stdout.write(
            f"Enqueued the reconcile of {options['kind']} as task {result.id}. "
            "Its counts are in the integrations_reconcile_finished log line and the "
            "integrations_mirror_reconcile_rows metric."
        )
