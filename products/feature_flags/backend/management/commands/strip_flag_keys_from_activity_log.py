"""Remove the keys of depended-on flags from the activity log entries of feature flags.

Each entry belongs to one flag, and every reader of that flag can read it, including a member whom access
control denies the flag it depends on. Two parts of an entry can hold that other flag's key:

- `detail.trigger.payload.flag_key` of a version bump that a dependency change caused.
- The `label` of a flag dependency in the release conditions of a logged `filters` value, before or after the
  change.

The activity description resolves the key from the flag id, so a reader who may see the flag still sees
its current key. Run `strip_flag_dependency_labels` first, because a save of a flag that still stores a
label logs that label again.

The command walks each team's flag entries by flag id on the (team_id, scope, item_id) index. The
created_at indexes leave out system and impersonated entries, which include dependency version bumps.
"""

from itertools import batched
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Q, TextField
from django.db.models.functions import Cast

from pydantic import JsonValue

from posthog.models import Team
from posthog.models.activity_logging.activity_log import ActivityLog

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels
from products.feature_flags.backend.flag_version_sync import FLAG_DEPENDENCY_UPDATED_JOB_TYPE

SCOPE = "FeatureFlag"


def without_dependency_flag_keys(detail: JsonValue) -> JsonValue:
    if not isinstance(detail, dict):
        return detail
    stripped = dict(detail)
    changes = detail.get("changes")
    if isinstance(changes, list):
        stripped["changes"] = [_filters_change_without_labels(change) for change in changes]
    trigger = detail.get("trigger")
    if (
        isinstance(trigger, dict)
        and trigger.get("job_type") == FLAG_DEPENDENCY_UPDATED_JOB_TYPE
        and isinstance(trigger.get("payload"), dict)
    ):
        payload = {key: value for key, value in trigger["payload"].items() if key != "flag_key"}
        stripped["trigger"] = {**trigger, "payload": payload}
    return stripped


def _filters_change_without_labels(change: JsonValue) -> JsonValue:
    if not isinstance(change, dict) or change.get("field") != "filters":
        return change
    return {
        key: without_flag_dependency_labels(value) if key in ("before", "after") else value
        for key, value in change.items()
    }


class Command(BaseCommand):
    help = "Remove the keys of depended-on flags from the activity log entries of feature flags."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Count the entries to change without writing.")
        parser.add_argument("--team-ids", type=int, nargs="+", help="Only these teams.")
        parser.add_argument("--start-after-team-id", type=int, default=0, help="Resume after this team id.")
        parser.add_argument("--flags-per-query", type=int, default=100, help="Flag ids to read entries for at once.")
        parser.add_argument("--rows-per-query", type=int, default=500, help="Entries to read per query.")

    def handle(
        self,
        *args: Any,
        dry_run: bool,
        team_ids: list[int] | None,
        start_after_team_id: int,
        flags_per_query: int,
        rows_per_query: int,
        **options: Any,
    ) -> None:
        teams = Team.objects.filter(id__gt=start_after_team_id).order_by("id")
        if team_ids:
            teams = teams.filter(id__in=team_ids)
        scanned = changed = 0
        for team_id in teams.values_list("id", flat=True).iterator():
            entries = ActivityLog.objects.filter(team_id=team_id, scope=SCOPE)
            item_ids = sorted(
                item_id for item_id in entries.values_list("item_id", flat=True).distinct() if item_id is not None
            )
            team_changed = 0
            for chunk in batched(item_ids, flags_per_query, strict=False):
                # Only an entry whose text holds a flag dependency or a flag key can change. The database
                # applies this filter. The entries that cannot change never reach Python.
                rows = (
                    entries.filter(item_id__in=chunk)
                    .annotate(detail_text=Cast("detail", TextField()))
                    .filter(Q(detail_text__contains='"type": "flag"') | Q(detail_text__contains='"flag_key"'))
                    .order_by("id")
                    .values_list("id", "detail")
                )
                # PgBouncer rules out a server-side cursor. The read pages by id to bound memory.
                page = list(rows[:rows_per_query])
                while page:
                    for entry_id, detail in page:
                        scanned += 1
                        stripped = without_dependency_flag_keys(detail)
                        if stripped == detail:
                            continue
                        if not dry_run:
                            ActivityLog.objects.filter(id=entry_id).update(detail=stripped)
                        team_changed += 1
                    page = list(rows.filter(id__gt=page[-1][0])[:rows_per_query])
            changed += team_changed
            if team_changed:
                self.stdout.write(f"team_id={team_id} changed={team_changed}")
        self.stdout.write(f"Done{' (dry run)' if dry_run else ''}: scanned={scanned} changed={changed}")
