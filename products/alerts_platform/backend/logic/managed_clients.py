"""Records which declarative clients, such as Terraform, still manage an alert.

A declarative client reads every resource it manages on each run, and writes only the ones whose
config changed. A read is therefore the signal that a client manages an alert. A write is a
signal too, because it comes from the same client.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from django.contrib.postgres.fields import ArrayField
from django.db import transaction
from django.db.models import DateTimeField, Func, JSONField, Q, TextField, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.db.models.lookups import IsNull, LessThan
from django.utils import timezone

from posthog.exceptions_capture import capture_exception

from products.alerts_platform.backend.facade.enums import ManagedClient
from products.alerts_platform.backend.models import PlatformAlertConfiguration

# Every `terraform plan` reads every resource it manages, and CI can run one plan for each pull
# request. One write a day for each alert holds the stamp to day precision.
READ_STAMP_INTERVAL: Final = timedelta(days=1)


def record_managed_access(*, team_id: int, public_id: UUID, client: ManagedClient, is_read: bool, at: datetime) -> None:
    """Stamps `at` as the time `client` last reached the alert with this public id.

    A read writes only when the stored time is older than `READ_STAMP_INTERVAL`, so a client that
    reads often costs one write a day. A write always stamps, because the request writes the row.
    A row another transaction holds, such as a check recording its outcome, is skipped rather than
    waited for, because the stamp runs before the response goes out. The next read stamps it.
    """
    stamp = at.astimezone(UTC).isoformat()
    configurations = PlatformAlertConfiguration.objects.for_team(team_id).filter(
        PlatformAlertConfiguration.with_destination_alert_ids([public_id])
    )
    if is_read:
        last = Cast(KeyTextTransform(client.value, "managed_via"), DateTimeField())
        configurations = configurations.filter(
            Q(IsNull(last, True)) | Q(LessThan(last, Value(at - READ_STAMP_INTERVAL)))
        )
    with transaction.atomic():
        free = list(configurations.select_for_update(skip_locked=True).values_list("id", flat=True))
        if not free:
            return
        # A queryset update, so the stamp moves neither `updated_at` nor the activity log: it is not
        # an edit of the alert.
        PlatformAlertConfiguration.objects.for_team(team_id).filter(id__in=free).update(
            managed_via=Func(
                "managed_via",
                Cast(Value([client.value]), ArrayField(TextField())),
                Cast(Value(json.dumps(stamp)), JSONField()),
                function="jsonb_set",
                output_field=JSONField(),
            )
        )


_KNOWN_CLIENTS: Final = frozenset(client.value for client in ManagedClient)
# The single-alert actions a declarative client calls. A list is not a read of one managed alert.
_STAMPED_ACTIONS: Final = frozenset({"retrieve", "create", "update", "partial_update"})


def record_managed_request(
    *,
    team_id: int,
    action: str | None,
    status_code: int,
    alert_id: str | None,
    event_source: str,
    method: str | None,
    managed_read_header: str | None,
    token_can_write: bool,
) -> None:
    if (
        action not in _STAMPED_ACTIONS
        or not 200 <= status_code < 300
        or alert_id is None
        or event_source not in _KNOWN_CLIENTS
    ):
        return
    is_read = method in ("GET", "HEAD")
    # A client that manages an alert must be able to write it, so a read from a token that cannot
    # write is no sign of management. Without this check, a read-only token could set the stamp,
    # because nothing verifies the user agent that names the client.
    if is_read and (not token_can_write or (managed_read_header or "").lower() == "skip"):
        return
    try:
        record_managed_access(
            team_id=team_id,
            public_id=UUID(alert_id),
            client=ManagedClient(event_source),
            is_read=is_read,
            at=timezone.now(),
        )
    except Exception as error:
        # The request already succeeded, and a client such as Terraform would retry a change it
        # already made if the response failed.
        capture_exception(error, additional_properties={"team_id": team_id, "action": action})


def managed_via_of(stored: dict[str, object]) -> dict[str, datetime]:
    """The stored map as times, without keys this version does not know or values it cannot read.

    Every runtime read of the alert calls it, so a bad value drops one stamp rather than failing them.
    """
    stamps: dict[str, datetime] = {}
    for key, value in (stored or {}).items():
        if key not in _KNOWN_CLIENTS or not isinstance(value, str):
            continue
        try:
            stamps[key] = datetime.fromisoformat(value)
        except ValueError:
            continue
    return stamps
