from functools import reduce
from operator import or_
from typing import Any

from django.core.management.base import BaseCommand, CommandParser
from django.db import transaction
from django.db.models import Q

import structlog

from products.cdp.backend.facade.models import HogFunction

logger = structlog.get_logger(__name__)

# Literal copies of the webhook-style specs in `logic/destination_configs.py` and of the logs, replay vision and
# billing alert event IDs, because a management command may only import its product's facade, and the logs and
# replay vision products do not export their event IDs.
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
MAX_LISTED_IDS = 50


class Command(BaseCommand):
    help = (
        "Store the URL input of existing logs, replay vision and billing alert destinations the same way new ones "
        "are stored: marked secret in inputs_schema and held in encrypted_inputs. Reports only, unless --apply is "
        "given. Safe to run again."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--team-id", type=int, help="Only process destinations of this team.")
        parser.add_argument("--apply", action="store_true", help="Write the changes. Without it, nothing is saved.")

    def handle(self, *args: Any, **options: Any) -> None:
        apply = options["apply"]
        has_url_input = reduce(
            or_,
            (
                Q(template_id=template_id, inputs__has_key=key)
                for template_id, key in URL_INPUT_KEY_BY_TEMPLATE_ID.items()
            ),
        )
        rows = HogFunction.objects.filter(
            has_url_input, deleted=False, type="internal_destination", filters__events__0__id__in=ALERT_EVENT_IDS
        )
        if options.get("team_id"):
            rows = rows.filter(team_id=options["team_id"])

        changed: list[str] = []
        skipped: list[str] = []
        errors: list[str] = []
        for row_id in rows.order_by("pk").values_list("id", flat=True).iterator():
            try:
                with transaction.atomic():
                    # Lock and re-read the row so an edit made after the scan is not overwritten.
                    hog_function = HogFunction.objects.select_for_update().get(pk=row_id)
                    if self._prepare(hog_function):
                        if apply:
                            hog_function.save()
                        changed.append(str(row_id))
                    else:
                        skipped.append(str(row_id))
            except Exception as e:
                errors.append(str(row_id))
                logger.exception("alert_destination_url_input_store_failed", hog_function_id=str(row_id), error=str(e))

        self.stdout.write(f"{'changed' if apply else 'would change'}: {len(changed)}")
        self.stdout.write(f"skipped: {len(skipped)} {skipped[:MAX_LISTED_IDS]}")
        self.stdout.write(f"errors: {len(errors)} {errors[:MAX_LISTED_IDS]}")
        if not apply:
            self.stdout.write("dry run, pass --apply to write")

    def _prepare(self, hog_function: HogFunction) -> bool:
        """Mark the URL input secret in the row's schema, so `save()` moves its value to `encrypted_inputs`.
        Returns False for a row that `save()` would lose inputs on, because `move_secret_inputs` drops every
        input whose key has no schema entry."""
        key = URL_INPUT_KEY_BY_TEMPLATE_ID.get(hog_function.template_id or "")
        inputs = hog_function.inputs or {}
        schema = hog_function.inputs_schema or []
        schema_keys = {entry.get("key") for entry in schema}
        if key not in inputs or not set(inputs) <= schema_keys:
            return False
        for entry in schema:
            if entry.get("key") == key:
                entry["secret"] = True
        return True
