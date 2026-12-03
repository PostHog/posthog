from __future__ import annotations

import json
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandParser

from products.tasks.backend.logic.services.dev_task_run import run_dev_task, show_dev_task_run_logs

PROTOCOL_KEY = "dev_task_run"
PROTOCOL_VERSION = 1
TIMEOUT_SECONDS_DEFAULT = 600


class Command(BaseCommand):
    requires_system_checks: list[str] = []
    help = (
        "DEBUG only: start a local Tasks cloud run, or read a run's conversation, as JSON lines. "
        "`hogli tasks:run` and `hogli tasks:logs` wrap it."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        actions = parser.add_subparsers(dest="action", required=True)
        run = actions.add_parser("run", help="Create a task and start a cloud run")
        run.add_argument("prompt")
        run.add_argument("--repo", default=None, help="org/name, or none for a run without a repository")
        run.add_argument("--user-email", default=None, help="Defaults to the first local user")
        run.add_argument("--team-id", type=int, default=None, help="Defaults to the user's first team")
        run.add_argument("--wait", action="store_true", help="Follow the run until it ends")
        run.add_argument("--no-github", action="store_true", help="Start the run without GitHub access")
        run.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS_DEFAULT, help="Seconds to wait")
        logs = actions.add_parser("logs", help="Print a run's conversation")
        logs.add_argument("run_id")
        logs.add_argument("--follow", action="store_true", help="Keep printing until the run ends")
        logs.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS_DEFAULT, help="Seconds to follow")

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG:
            self._emit({"event": "error", "message": "dev_task_run only runs with DEBUG on, on a local stack"})
            raise SystemExit(2)
        if options["action"] == "run":
            ok = run_dev_task(
                prompt=options["prompt"],
                repo=options["repo"],
                user_email=options["user_email"],
                team_id=options["team_id"],
                github=not options["no_github"],
                wait=options["wait"],
                timeout_seconds=options["timeout"],
                emit=self._emit,
            )
        else:
            ok = show_dev_task_run_logs(
                run_id=options["run_id"], follow=options["follow"], timeout_seconds=options["timeout"], emit=self._emit
            )
        if not ok:
            raise SystemExit(1)

    def _emit(self, event: dict[str, Any]) -> None:
        self.stdout.write(json.dumps({PROTOCOL_KEY: PROTOCOL_VERSION, **event}, default=str, ensure_ascii=False))
        self.stdout.flush()
