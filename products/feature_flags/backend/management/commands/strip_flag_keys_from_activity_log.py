"""Remove the keys of depended-on flags from the activity log entries of feature flags.

Each entry belongs to one flag, and every reader of that flag can read it, including a member whom access
control denies the flag it depends on. Two parts of an entry can hold that other flag's key:

- `detail.trigger.payload.flag_key` of a version bump that a dependency change caused.
- The `label` of a flag dependency in the release conditions of a logged `filters` value, before or after the
  change.

The activity description resolves the key from the flag id, so a reader who may see the flag still sees
its current key.

The command walks each team's flag entries by flag id on the (team_id, scope, item_id) index. The
created_at indexes leave out system and impersonated entries, which include dependency version bumps.
"""

from collections.abc import Iterable, Iterator
from itertools import batched
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Q, TextField
from django.db.models.functions import Cast

from pydantic import JsonValue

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


def _team_ids_with_flag_entries(start_after: int) -> Iterator[int]:
    # An entry outlives its team, so the ids come from the entries and not from Team rows.
    last = start_after
    while (
        team_id := ActivityLog.objects.filter(scope=SCOPE, team_id__gt=last)
        .order_by("team_id")
        .values_list("team_id", flat=True)
        .first()
    ) is not None:
        yield team_id
        last = team_id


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
        walked: Iterable[int] = (
            sorted({team_id for team_id in team_ids if team_id > start_after_team_id})
            if team_ids
            else _team_ids_with_flag_entries(start_after_team_id)
        )
        scanned = changed = 0
        for team_id in walked:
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
                    .values_list("id", flat=True)
                )
                # PgBouncer rules out a server-side cursor. The details load in batches by id to bound memory.
                for id_batch in batched(list(rows), rows_per_query, strict=False):
                    for entry_id, detail in ActivityLog.objects.filter(id__in=id_batch).values_list("id", "detail"):
                        scanned += 1
                        stripped = without_dependency_flag_keys(detail)
                        if stripped == detail:
                            continue
                        if not dry_run:
                            ActivityLog.objects.filter(id=entry_id).update(detail=stripped)
                        team_changed += 1
            changed += team_changed
            if team_changed:
                self.stdout.write(f"team_id={team_id} changed={team_changed}")
        self.stdout.write(f"Done{' (dry run)' if dry_run else ''}: scanned={scanned} changed={changed}")
