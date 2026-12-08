import json
import uuid
import base64
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from posthog.api.capture import capture_batch_internal
from posthog.api.integration_push_tokens import DEVICE_SUBSCRIPTION_PREFIX
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.client.connection import Workload
from posthog.dataclasses import frozen
from posthog.integrations import CrossTeamFilter, IntegrationManager
from posthog.models.person.util import get_persons_by_uuids
from posthog.models.team import Team
from posthog.redis import get_client

STOP_KEY = "rewrap_push_tokens:stop"
MAX_BATCH_SIZE = 10_000
EVENT_SOURCE = "rewrap_push_tokens"

# Filter on the latest version only. A filter before argMax would skip a newer version that
# unset the token and pick an older one that still holds it, which re-emits a removed device.
PERSONS_WITH_PUSH_TOKENS = """
SELECT id, argMax(properties, version) AS props
FROM person
WHERE team_id = %(team_id)s AND id > %(after)s
GROUP BY id
HAVING argMax(is_deleted, version) = 0 AND position(props, %(prefix)s) > 0
ORDER BY id
LIMIT %(limit)s
SETTINGS optimize_aggregation_in_order = 1
"""


class Command(BaseCommand):
    help = (
        "Re-encrypt push device tokens in person properties with the first key in ENCRYPTION_SALT_KEYS, "
        "by sending a $set through capture. Run it after you add a new key at the front of the list, "
        "and before you remove the old key. The push sender drops a token it cannot decrypt, "
        f"so a device on a removed key gets no push. Set the Redis key {STOP_KEY} to stop it between batches. "
        "Each token is checked against the persons store just before its $set, and skipped if it changed. "
        "A logout that lands between that check and the $set can still have its token restored. "
        "Remove the old key only after a fresh dry run would re-emit nothing: a live run's counts show what "
        "capture accepted, not what the persons store holds."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, help="Only this team")
        parser.add_argument("--batch-size", type=int, default=500)
        parser.add_argument("--live-run", action="store_true", help="Send the events (default is a dry run)")

    def handle(self, *args: Any, **options: Any) -> None:
        live = options["live_run"]
        if not 1 <= options["batch_size"] <= MAX_BATCH_SIZE:
            raise CommandError(f"--batch-size must be between 1 and {MAX_BATCH_SIZE}")
        if options["team_id"] is not None and options["team_id"] < 1:
            raise CommandError("--team-id must be at least 1")
        # Only the keys the push sender holds. EncryptedFieldMixin also trusts legacy SECRET_KEY-derived keys,
        # which would turn a value the sender rejects into one it accepts.
        ring = [Fernet(base64.urlsafe_b64encode(k.encode("utf-8"))) for k in settings.ENCRYPTION_SALT_KEYS]
        primary, cipher = ring[0], MultiFernet(ring)
        team_ids = (
            [options["team_id"]]
            if options["team_id"]
            else sorted(
                {
                    row.team_id
                    for row in IntegrationManager.kinds("apns", "firebase").list_across_teams(CrossTeamFilter())
                }
            )
        )

        rewrapped = unreadable = failed = changed = 0
        for team in Team.objects.filter(id__in=team_ids).order_by("id"):
            after = "00000000-0000-0000-0000-000000000000"
            while True:
                if get_client().exists(STOP_KEY):
                    self.stdout.write(f"Kill switch {STOP_KEY} is set: stopped at team {team.id} after {after}.")
                    return self._report(live, rewrapped, unreadable, failed, changed)
                rows = sync_execute(
                    PERSONS_WITH_PUSH_TOKENS,
                    {
                        "team_id": team.id,
                        "after": after,
                        "prefix": DEVICE_SUBSCRIPTION_PREFIX,
                        "limit": options["batch_size"],
                    },
                    workload=Workload.OFFLINE,
                    team_id=team.id,
                )
                if not rows:
                    break
                after = str(rows[-1][0])

                sets: dict[str, dict[str, tuple[str, str]]] = {}
                for person_uuid, props in rows:
                    found = _rewrap(props, cipher, primary)
                    unreadable += found.unreadable
                    if found.tokens:
                        sets[str(person_uuid)] = found.tokens
                if not sets:
                    continue

                # Check the tokens against the persons store right before the $set. It is ahead of ClickHouse,
                # so a logout applied there since the scan stays removed.
                persons = {
                    str(p.uuid): p
                    for p in get_persons_by_uuids(team.id, list(sets), distinct_id_limit=1)
                    if p.distinct_ids
                }
                to_set: dict[str, dict[str, str]] = {}
                for person_uuid, tokens in sets.items():
                    if person_uuid not in persons:
                        failed += 1
                        continue
                    current = persons[person_uuid].properties or {}
                    still_there = {k: new for k, (old, new) in tokens.items() if current.get(k) == old}
                    changed += len(tokens) - len(still_there)
                    if still_there:
                        to_set[person_uuid] = still_there
                events = [
                    {
                        "event": "$set",
                        "distinct_id": persons[person_uuid].distinct_ids[0],
                        "event_uuid": str(uuid.uuid4()),
                        "properties": {"$set": rewrap, "$update_person_last_seen_at": False},
                        "options": {"process_person_profile": True},
                    }
                    for person_uuid, rewrap in to_set.items()
                ]
                if not live or not events:
                    rewrapped += len(events)
                    continue
                result = capture_batch_internal(
                    events=events, token=team.api_token, event_source=EVENT_SOURCE, process_person_profile=True
                )
                # Capture acks the event but skips the person update, so the token stays on the old key.
                skipped = [
                    u
                    for u in result.warnings
                    if result.results.get(u, {}).get("details") == "person_processing_disabled"
                ]
                not_stored = len(result.dropped) + len(result.retried) + len(result.unaccounted) + len(skipped)
                rewrapped += len(events) - not_stored
                failed += not_stored

        self._report(live, rewrapped, unreadable, failed, changed)

    def _report(self, live: bool, rewrapped: int, unreadable: int, failed: int, changed: int) -> None:
        verb = "re-emitted" if live else "would re-emit"
        self.stdout.write(f"Done. {verb}={rewrapped} unreadable={unreadable} failed={failed} changed={changed}")


@frozen
class _Rewrap:
    # Property key -> (scanned ciphertext, ciphertext under the primary key).
    tokens: dict[str, tuple[str, str]]
    unreadable: int


def _rewrap(properties: str, cipher: MultiFernet, primary: Fernet) -> _Rewrap:
    rewrap: dict[str, tuple[str, str]] = {}
    unreadable = 0
    for key, value in json.loads(properties).items():
        if not key.startswith(DEVICE_SUBSCRIPTION_PREFIX) or not isinstance(value, str):
            continue
        try:
            primary.decrypt(value.encode("utf-8"))
            continue
        except InvalidToken:
            pass
        try:
            rewrap[key] = (value, cipher.rotate(value.encode("utf-8")).decode("utf-8"))
        except InvalidToken:
            # No key in the ring opens it, so leave it. The sender already ignores it.
            unreadable += 1
    return _Rewrap(tokens=rewrap, unreadable=unreadable)
