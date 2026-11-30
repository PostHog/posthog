from typing import Any

from django.core.cache import cache
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from dateutil import parser

from posthog.tasks.ai_observability_usage_report import USAGE_REPORT_DISPATCH_LOCK_TIMEOUT_SECONDS
from posthog.tasks.mcp_analytics_usage_report import send_mcp_analytics_usage_reports


def usage_report_dispatch_lock_key(date: str) -> str:
    return f"mcp-analytics-usage-report-dispatch:{date}"


class Command(BaseCommand):
    help = "Send the MCP analytics usage report for a given day"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Print information instead of sending it")
        parser.add_argument("--date", type=str, help="The date to be run in format YYYY-MM-DD")
        parser.add_argument("--async", action="store_true", help="Run the task asynchronously")
        parser.add_argument("--org-ids", type=str, help="Comma-separated list of organization UUIDs to process")

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        date = self._normalized_date(options["date"])
        org_ids_str = options.get("org_ids")
        organization_ids = [oid.strip() for oid in (org_ids_str or "").split(",") if oid.strip()] or None

        # The task's already-reported lookup cannot see emissions that are not ingested yet, so it does not
        # stop two dispatches seconds apart. This atomic claim does. It is never released on success.
        if not dry_run and not cache.add(
            usage_report_dispatch_lock_key(date), "1", timeout=USAGE_REPORT_DISPATCH_LOCK_TIMEOUT_SECONDS
        ):
            raise CommandError(f"A usage report run for {date} was already dispatched and may still be emitting.")

        # The task raises only before it emits, so a failure releases the claim. Ctrl+C keeps it on purpose.
        try:
            if options["async"]:
                send_mcp_analytics_usage_reports.delay(dry_run=dry_run, at=date, organization_ids=organization_ids)
            else:
                send_mcp_analytics_usage_reports(dry_run=dry_run, at=date, organization_ids=organization_ids)
        except Exception:
            if not dry_run:
                cache.delete(usage_report_dispatch_lock_key(date))
            raise

    def _normalized_date(self, date: str | None) -> str:
        # The claim key is a literal string, so every spelling of one date must map to the same key.
        if not date:
            return timezone.now().date().isoformat()
        try:
            return parser.parse(date).date().isoformat()
        except (ValueError, OverflowError) as e:
            raise CommandError(f"Could not read '{date}' as a date. Use the format YYYY-MM-DD.") from e
