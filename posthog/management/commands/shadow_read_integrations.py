from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from posthog.integrations.mirror.reconcile import known_kinds
from posthog.integrations.rollout import ALL_KINDS
from posthog.integrations.shadow.sweep import DEFAULT_ROWS_PER_SECOND, InvalidSweep, start_sweep


class Command(BaseCommand):
    help = (
        "Compare every integration row of one kind with the credentials service, once, for the teams that the "
        "shadow-read and dual-write flags enroll. The work runs in Celery tasks on the integrations queue, "
        "because only the worker can sign the requests."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--kind", required=True, help=f"One integration kind. {ALL_KINDS!r} is refused.")
        parser.add_argument("--team", type=int, help="Compare only the rows of this team.")
        parser.add_argument(
            "--rows-per-second",
            type=float,
            default=DEFAULT_ROWS_PER_SECOND,
            help=f"Most rows to compare per second (default {DEFAULT_ROWS_PER_SECOND:g})",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        kind = options["kind"]
        if kind == ALL_KINDS:
            raise CommandError(f"--kind must name one kind. The sweep refuses {ALL_KINDS!r}.")
        if kind not in known_kinds():
            raise CommandError(f"--kind {kind!r} is not a known integration kind")
        if not settings.CREDENTIALS_SERVICE_URL:
            raise CommandError("CREDENTIALS_SERVICE_URL is empty, so the task would do nothing")
        try:
            result = start_sweep(kind=kind, team_id=options["team"], rows_per_second=options["rows_per_second"])
        except InvalidSweep as error:
            raise CommandError(str(error)) from error
        self.stdout.write(
            f"Enqueued the shadow read sweep of {kind} as task {result.id}. Its counts are in the "
            "integrations_shadow_sweep_finished log line and in integrations_shadow_read_total."
        )
