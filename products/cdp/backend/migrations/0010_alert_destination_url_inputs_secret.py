from functools import reduce
from operator import or_

from django.db import migrations
from django.db.models import Q

import structlog

logger = structlog.get_logger(__name__)

CHUNK_SIZE = 500

# Frozen copies of the alert destination specs and event IDs, because a migration must not import app code that can change.
URL_INPUT_KEY_BY_TEMPLATE_ID = {
    "template-webhook": "url",
    "template-discord": "webhookUrl",
    "template-microsoft-teams": "webhookUrl",
}
ALERT_EVENT_IDS = (
    "$logs_alert_firing",
    "$logs_alert_resolved",
    "$logs_alert_auto_disabled",
    "$logs_alert_errored",
    "$logs_alert_incident_opened",
    "$logs_alert_incident_closed",
    "$replay_vision_alert_firing",
    "$replay_vision_alert_resolved",
    "$replay_vision_alert_auto_disabled",
    "$replay_vision_alert_errored",
    "$replay_vision_alert_match",
    "$billing_alert_firing",
    "$billing_alert_resolved",
    "$billing_alert_errored",
    "$billing_alert_auto_disabled",
)


def store_alert_destination_url_inputs_as_secret(apps, schema_editor):
    """Store the URL input of existing alert destinations the way new ones store it: marked secret in
    `inputs_schema` and held in `encrypted_inputs`."""
    HogFunction = apps.get_model("cdp", "HogFunction")
    db_alias = schema_editor.connection.alias

    has_url_input = reduce(
        or_,
        (Q(template_id=template_id, inputs__has_key=key) for template_id, key in URL_INPUT_KEY_BY_TEMPLATE_ID.items()),
    )
    rows = (
        HogFunction.objects.using(db_alias)
        .filter(has_url_input, deleted=False, type="internal_destination", filters__events__0__id__in=ALERT_EVENT_IDS)
        .only("id", "template_id", "inputs", "inputs_schema", "encrypted_inputs")
        .order_by("pk")
    )

    updated = 0
    for row in rows.iterator(chunk_size=CHUNK_SIZE):
        key = URL_INPUT_KEY_BY_TEMPLATE_ID[row.template_id]
        schema_entry = next((entry for entry in row.inputs_schema or [] if entry.get("key") == key), None)
        if schema_entry is None:
            continue
        schema_entry["secret"] = True
        encrypted_inputs = row.encrypted_inputs or {}
        value = row.inputs.pop(key)
        encrypted_inputs.setdefault(key, value)
        row.encrypted_inputs = encrypted_inputs
        row.save(update_fields=["inputs", "inputs_schema", "encrypted_inputs"])
        updated += 1

    logger.info("alert_destination_url_inputs_stored_as_secret", updated_rows=updated)


class Migration(migrations.Migration):
    dependencies = [
        ("cdp", "0009_disable_signals_report_ready_destinations"),
    ]

    operations = [
        migrations.RunPython(store_alert_destination_url_inputs_as_secret, migrations.RunPython.noop, elidable=True),
    ]
