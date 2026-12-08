from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from products.data_modeling.backend.facade.api import resync_team_lineage, teams_with_saved_query_nodes
from products.data_modeling.backend.facade.contracts import LineageResyncOutcome, TeamLineageResync


class Command(BaseCommand):
    help = (
        "Rebuild the incoming lineage edges of saved queries with the current parser. "
        "Lists the parents each view gains or loses. Skips suspended views, because a sync can resume them. "
        "Dry run unless --apply."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, action="append", dest="team_ids", help="Limit to this team.")
        parser.add_argument(
            "--resume-after-team-id", type=int, default=None, help="Skip teams up to and including this id."
        )
        parser.add_argument("--apply", action="store_true", default=False, help="Write the edges.")

    def handle(self, *args: Any, team_ids: list[int] | None, resume_after_team_id: int | None, apply: bool, **options):
        results = [
            self._report(resync_team_lineage(team_id, apply=apply))
            for team_id in teams_with_saved_query_nodes(team_ids, resume_after_team_id)
        ]

        mode = "applied" if apply else "dry run"
        totals = ", ".join(
            f"{outcome.label.lower()} {sum(result.count(outcome) for result in results)}"
            for outcome in LineageResyncOutcome
        )
        self.stdout.write(f"{mode}: checked {sum(result.checked for result in results)} saved queries, {totals}")
        failed_team_ids = [str(result.team_id) for result in results if result.load_error or result.reconcile_error]
        if failed_team_ids:
            self.stderr.write(f"teams to re-run: {', '.join(failed_team_ids)}")

    def _report(self, result: TeamLineageResync) -> TeamLineageResync:
        if result.load_error:
            self.stderr.write(f"team {result.team_id}: FAILED to load: {result.load_error}")
            return result
        for line in result.lines:
            stream = self.stderr if line.outcome == LineageResyncOutcome.FAILED else self.stdout
            stream.write(
                f"team {result.team_id}: {line.outcome.label} {line.saved_query_name} "
                f"({line.saved_query_id}): {line.detail}"
            )
        if result.reconcile_error:
            self.stderr.write(f"team {result.team_id}: FAILED to reconcile schedules: {result.reconcile_error}")
        self.stdout.write(f"team {result.team_id} done: checked {result.checked}")
        return result
