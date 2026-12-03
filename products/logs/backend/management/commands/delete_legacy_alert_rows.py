from typing import Any

from django.core.management.base import BaseCommand, CommandError

from products.alerts.backend.legacy_row_delete import (
    delete_orphaned_thresholds,
    delete_rows as delete_insight_rows,
)
from products.alerts_platform.backend.facade.api import switch_off_legacy_rows
from products.alerts_platform.backend.facade.contracts import SourceKind
from products.alerts_platform.backend.facade.legacy_row_switch_off_command import add_switch_off_arguments
from products.logs.backend.legacy_row_delete import delete_rows as delete_logs_rows

# In logs because logs already depends on alerts, and an import the other way would close a product cycle.
DELETERS = {SourceKind.INSIGHT: delete_insight_rows, SourceKind.LOGS: delete_logs_rows}


class Command(BaseCommand):
    help = (
        "Temporary, removed in G3 with the legacy alert models. Delete the legacy row of every alert the alerts "
        "platform owns, per team, in batches, with its check, event and subscription rows. For insight, also "
        "delete those rows' thresholds and every threshold no row uses. The platform copy and its destinations "
        "are not changed, and nothing is written to the activity log. Writes nothing without --apply."
    )

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--source", required=True, choices=[kind.value for kind in DELETERS])
        add_switch_off_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        source, apply = SourceKind(options["source"]), options["apply"]
        verb = "deleted" if apply else "to delete"
        run = switch_off_legacy_rows(
            source_kind=source,
            team_ids=options["team_ids"],
            switch_off=DELETERS[source],
            batch_size=options["batch_size"],
            apply=apply,
        )
        for team in run.teams:
            self.stdout.write(
                f"Team {team.team_id}: {team.owned_alerts} platform-owned alerts, {team.switched_off} rows {verb}"
            )
        self.stdout.write(
            f"{source.value}: {len(run.teams)} teams, {sum(team.owned_alerts for team in run.teams)} platform-owned "
            f"alerts, {sum(team.switched_off for team in run.teams)} rows {verb}" + ("" if apply else " (dry run)")
        )
        if source == SourceKind.INSIGHT:
            thresholds = delete_orphaned_thresholds(
                team_ids=options["team_ids"], batch_size=options["batch_size"], apply=apply
            )
            for team_id, count in sorted(thresholds.items()):
                self.stdout.write(f"Team {team_id}: {count} unused thresholds {verb}")
            self.stdout.write(
                f"insight: {thresholds.total()} unused thresholds {verb}" + ("" if apply else " (dry run)")
            )
        if run.failed_team_ids:
            raise CommandError(f"Failed for teams: {', '.join(map(str, run.failed_team_ids))}")
