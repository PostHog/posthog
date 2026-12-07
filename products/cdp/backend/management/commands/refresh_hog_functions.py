from django.core.management.base import BaseCommand, CommandError

from products.cdp.backend.services.hog_function_refresh import EXECUTED_TYPES, RefreshCannotSign, refresh_hog_functions


class _CommandOutput:
    def __init__(self, command: BaseCommand) -> None:
        self._command = command

    def info(self, message: str) -> None:
        self._command.stdout.write(message)

    def warning(self, message: str) -> None:
        self._command.stdout.write(self._command.style.WARNING(message))

    def success(self, message: str) -> None:
        self._command.stdout.write(self._command.style.SUCCESS(message))


class Command(BaseCommand):
    help = (
        "Refresh HogFunctions (both enabled and disabled) by re-saving them, which recompiles their "
        "code, masking, filters, hog input templates and mappings, stamps them with the current runtime contract "
        "and signs their bytecode"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--team-id", type=int, help="Team ID to refresh HogFunctions for (if not provided, processes all teams)"
        )
        parser.add_argument(
            "--hog-function-id",
            type=str,
            help="Specific HogFunction ID to refresh (if provided, only this function is processed)",
        )
        parser.add_argument(
            "--type",
            action="append",
            choices=EXECUTED_TYPES,
            help="Function type to refresh. Repeatable. Defaults to destination.",
        )
        parser.add_argument(
            "--templates",
            action="store_true",
            help="Also re-save every function template, which recompiles and signs the code workflow steps run.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Recompile and report what would be stamped or skipped, without saving anything.",
        )

    def handle(self, *args, **options):
        try:
            self._refresh(options)
        except RefreshCannotSign as e:
            raise CommandError(str(e))

    def _refresh(self, options):
        refresh_hog_functions(
            _CommandOutput(self),
            types=options.get("type") or ["destination"],
            team_id=options.get("team_id"),
            hog_function_id=options.get("hog_function_id"),
            templates=options.get("templates", False),
            dry_run=options.get("dry_run", False),
        )
