import dataclasses

from posthog.models.activity_logging.activity_log import Change, Detail, Trigger, changes_between, log_activity
from posthog.models.signals import model_activity_signal, mutable_receiver

from products.feature_flags.backend.dependency_labels import without_flag_dependency_labels
from products.feature_flags.backend.facade.enums import SCHEDULED_CHANGE_JOB_TYPE
from products.feature_flags.backend.models.feature_flag import FeatureFlag

# Lives here, not in api/feature_flag.py, so it can wire at AppConfig.ready() without dragging that
# viewset (which pulls scipy via the dashboard -> error-tracking query runners cross-import) onto the
# django.setup() path. Flags are mutated outside web requests (cohort recalculation, scheduled
# changes), so the audit log must connect in every process.


def _without_dependency_labels(change: Change) -> Change:
    if change.field != "filters":
        return change
    return dataclasses.replace(
        change,
        before=without_flag_dependency_labels(change.before),
        after=without_flag_dependency_labels(change.after),
    )


@mutable_receiver(model_activity_signal, sender=FeatureFlag)
def handle_feature_flag_change(
    sender,
    scope,
    before_update,
    after_update,
    activity,
    was_impersonated=False,
    **kwargs,
):
    # Extract scheduled change context if present
    scheduled_change_context = getattr(after_update, "_scheduled_change_context", {})
    scheduled_change_id = scheduled_change_context.get("scheduled_change_id")
    is_scheduled_change = scheduled_change_id is not None

    # A caller that rewrites the flag as a side effect of another action (for example the
    # experiment exposure freeze) sets _activity_trigger on the instance before the gated
    # write, so the log entry can say what drove the rewrite instead of reading as a
    # manual edit. An explicit caller trigger wins over the derived scheduled-change one.
    trigger = getattr(after_update, "_activity_trigger", None)
    if is_scheduled_change and trigger is None:
        trigger = Trigger(
            job_type=SCHEDULED_CHANGE_JOB_TYPE,
            job_id=str(scheduled_change_id),
            payload={"scheduled_change_id": scheduled_change_id},
        )

    # A save that leaves filters out of update_fields does not drop the labels of the instance it saves.
    changes = [
        change
        for change in map(
            _without_dependency_labels, changes_between(scope, previous=before_update, current=after_update)
        )
        if change.field != "filters" or change.before != change.after
    ]
    resolved_activity = activity
    deleted_change = next((change for change in changes if change.field == "deleted"), None)
    if deleted_change:
        if bool(deleted_change.after):
            resolved_activity = "deleted"
        elif bool(deleted_change.before):
            resolved_activity = "restored"

    log_activity(
        organization_id=after_update.team.organization_id,
        team_id=after_update.team_id,
        user=after_update.last_modified_by,
        was_impersonated=was_impersonated,
        item_id=after_update.id,
        scope=scope,
        activity=resolved_activity,
        detail=Detail(
            changes=changes,
            name=after_update.key,
            trigger=trigger,
            context=getattr(after_update, "_activity_context", None),
        ),
    )
