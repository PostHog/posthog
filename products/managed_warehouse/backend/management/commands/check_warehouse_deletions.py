import json
from functools import partial
from typing import Any
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from products.managed_warehouse.backend.backfill_trino import trino_backend_for
from products.managed_warehouse.backend.deletion_probe import run_probe
from products.managed_warehouse.backend.trino_connection import connect_managed_warehouse_trino


class Command(BaseCommand):
    help = (
        "Test deletions on a disposable table. Use DEBUG=True and a hosted development HogLake warehouse "
        "with an existing writable deletion_probe schema. Run python manage.py check_warehouse_deletions "
        "--organization-id ORG_UUID, then repeat with --concurrent."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--organization-id", type=UUID, required=True)
        parser.add_argument(
            "--concurrent",
            action="store_true",
            help=(
                "Append control rows during mutations. Requires SELECT on system.runtime.tasks. "
                "A query_tasks_only result confirms overlapping tasks on one node. "
                "It cannot establish partition-level overlap or a commit race."
            ),
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG:
            raise CommandError("Run this probe in a development environment only.")
        organization_id = str(options["organization_id"])
        if trino_backend_for(organization_id) != "hoglake":
            raise CommandError("Choose a development organization with a HogLake catalog.")
        connect = partial(
            connect_managed_warehouse_trino,
            organization_id,
            source="posthog-deletion-probe",
            session_properties={"query_max_run_time": "2m"},
        )
        result = run_probe(connect, concurrent=options["concurrent"])
        self.stdout.write(json.dumps(result))
