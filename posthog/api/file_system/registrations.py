from __future__ import annotations

from typing import Any

from posthog.api.file_system.deletion import (
    HOG_FUNCTION_TYPES,
    DeletionContext,
    RestoreContext,
    register_file_system_type,
    register_post_delete_batch_hook,
    register_post_delete_hook,
    register_post_restore_hook,
    register_pre_delete_hook,
    register_pre_restore_hook,
)
from posthog.helpers.impersonation import is_impersonated
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity
from posthog.models.user import User

from products.cdp.backend.internal_events import INTERNAL_EVENT_READ_SCOPES
from products.cdp.backend.models.hog_functions.utils import humanize_hog_function_type


def _first_non_blank(*values: str | None) -> str | None:
    for value in values:
        if value is None:
            continue
        candidate = value.strip()
        if candidate:
            return candidate
    return None


def _log_deletion_activity(
    context: DeletionContext,
    *,
    scope: str,
    item_id: Any,
    name: str | None = None,
    short_id: str | None = None,
    object_type: str | None = None,
    changes: list[Change] | None = None,
) -> None:
    organization = context.organization
    if not organization:
        return

    team_id = getattr(context.team, "id", None)
    display_name = _first_non_blank(name, short_id, object_type) or scope
    log_activity(
        organization_id=organization.id,
        team_id=team_id,
        user=context.user,
        was_impersonated=is_impersonated(context.request),
        item_id=str(item_id),
        scope=scope,
        activity="deleted",
        detail=Detail(name=display_name, short_id=short_id, type=object_type, changes=changes),
    )


def _log_restore_activity(
    context: RestoreContext,
    *,
    scope: str,
    item_id: Any,
    name: str | None = None,
    short_id: str | None = None,
    object_type: str | None = None,
    extra_changes: list[Change] | None = None,
) -> None:
    organization = context.organization
    if not organization:
        return

    team_id = getattr(context.team, "id", None)
    changes = list(extra_changes or [])
    changes.append(Change(type=scope, action="changed", field="deleted", before=True, after=False))
    display_name = _first_non_blank(name, short_id, object_type) or scope
    log_activity(
        organization_id=organization.id,
        team_id=team_id,
        user=context.user,
        was_impersonated=is_impersonated(context.request),
        item_id=str(item_id),
        scope=scope,
        activity="restored",
        detail=Detail(name=display_name, short_id=short_id, type=object_type, changes=changes),
    )


def _dashboard_post_delete(context: DeletionContext, dashboard: Any) -> None:
    _log_deletion_activity(
        context,
        scope="Dashboard",
        item_id=dashboard.id,
        name=_first_non_blank(getattr(dashboard, "name", None)) or "Untitled dashboard",
        object_type="dashboard",
    )


def _dashboard_post_restore(context: RestoreContext, dashboard: Any) -> None:
    _log_restore_activity(
        context,
        scope="Dashboard",
        item_id=dashboard.id,
        name=_first_non_blank(getattr(dashboard, "name", None)) or "Untitled dashboard",
        object_type="dashboard",
    )


def _insights_post_delete(insights: list[Any]) -> None:
    # The insight API's delete removes the insight's alerts too. Without this, an alert outlives its
    # insight: the insight scheduler skips it, and it stays enabled with no check ever again.
    # One call for the whole request, because each call starts a cleanup workflow after the commit.
    # Imported here because these registrations load during django.setup(), and the alerts facade
    # pulls the query and Temporal stacks onto every process's startup path.
    from products.alerts.backend.facade.api import delete_insight_alerts  # noqa: PLC0415

    delete_insight_alerts([insight.id for insight in insights])


def _insight_post_delete(context: DeletionContext, insight: Any) -> None:
    _log_deletion_activity(
        context,
        scope="Insight",
        item_id=insight.id,
        name=_first_non_blank(getattr(insight, "name", None), getattr(insight, "derived_name", None))
        or "Untitled insight",
        short_id=getattr(insight, "short_id", None),
        object_type="insight",
    )


def _insight_post_restore(context: RestoreContext, insight: Any) -> None:
    _log_restore_activity(
        context,
        scope="Insight",
        item_id=insight.id,
        name=_first_non_blank(getattr(insight, "name", None), getattr(insight, "derived_name", None))
        or "Untitled insight",
        short_id=getattr(insight, "short_id", None),
        object_type="insight",
    )


def _playlist_post_restore(context: RestoreContext, playlist: Any) -> None:
    # Deferred: session_recording_playlist_api pulls session_recording_api -> the session_summary
    # temporal workflow (-> google-genai). This module is imported from AppConfig.ready(), so a
    # module-level import would drag all of that onto every process's startup path.
    from products.session_replay.backend.api.session_recording_playlist_api import (
        log_playlist_activity,  # noqa: PLC0415
    )

    organization = context.organization
    if not organization:
        return
    team = context.team
    team_id = getattr(team, "id", None) if team is not None else None
    if not isinstance(team_id, int):
        return
    user = context.user
    if not isinstance(user, User):
        return
    short_id = getattr(playlist, "short_id", None)
    if short_id is None:
        return
    log_playlist_activity(
        activity="restored",
        playlist=playlist,
        playlist_id=playlist.id,
        playlist_short_id=str(short_id),
        organization_id=organization.id,
        team_id=team_id,
        user=user,
        was_impersonated=is_impersonated(context.request),
        changes=[
            Change(
                type="SessionRecordingPlaylist",
                action="changed",
                field="deleted",
                before=True,
                after=False,
            )
        ],
    )


def _playlist_post_delete(context: DeletionContext, playlist: Any) -> None:
    from products.session_replay.backend.api.session_recording_playlist_api import (
        log_playlist_activity,  # noqa: PLC0415
    )

    organization = context.organization
    if not organization:
        return

    team = context.team
    team_id = getattr(team, "id", None) if team is not None else None
    if not isinstance(team_id, int):
        return

    user = context.user
    if not isinstance(user, User):
        return

    short_id = getattr(playlist, "short_id", None)
    if short_id is None:
        return

    log_playlist_activity(
        activity="deleted",
        playlist=playlist,
        playlist_id=playlist.id,
        playlist_short_id=str(short_id),
        organization_id=organization.id,
        team_id=team_id,
        user=user,
        was_impersonated=is_impersonated(context.request),
        changes=[
            Change(
                type="SessionRecordingPlaylist",
                action="changed",
                field="deleted",
                before=False,
                after=True,
            )
        ],
    )


def _cohort_post_delete(context: DeletionContext, cohort: Any) -> None:
    _log_deletion_activity(
        context,
        scope="Cohort",
        item_id=cohort.id,
        name=_first_non_blank(getattr(cohort, "name", None)) or "Untitled cohort",
        object_type="cohort",
    )


def _cohort_pre_restore(context: RestoreContext, cohort: Any) -> None:
    from rest_framework.exceptions import ValidationError  # noqa: PLC0415

    from posthog.api.cohort import (  # noqa: PLC0415 — keeps the cohort API off the import path
        QUERY_COHORT_REFUSAL,
        _token_can_read,
        restricts_any_property,
        unreadable_criteria_refusal,
        validate_cohort_restorable,
    )
    from posthog.permissions import request_subject  # noqa: PLC0415
    from posthog.utils import safe_int  # noqa: PLC0415

    request = context.request
    if cohort.query and restricts_any_property(context.user, cohort.team):
        raise ValidationError(detail=QUERY_COHORT_REFUSAL, code="restricted_property")
    # A static cohort's members are a stored list, so restoring it runs no criteria.
    if not cohort.is_static and restricts_any_property(context.user, cohort.team):
        criteria = cohort.filters if cohort.filters else {"properties": cohort.properties.to_dict()}
        refusal = unreadable_criteria_refusal(
            criteria,
            stored_filters=criteria,
            team=cohort.team,
            user=context.user,
            can_read_resource=lambda resource: request is None or _token_can_read(request, resource),
        )
        if refusal:
            raise ValidationError(detail=refusal, code="restricted_property")
    if request is None:
        validate_cohort_restorable(cohort, None, restored_with_it=frozenset())
        return
    # The undo request restores its cohorts one at a time in ref order, so a cohort that an earlier one includes can still be deleted here.
    refs = (
        safe_int(item.get("ref"))
        for item in request.data.get("items", [])
        if str(item.get("type", "")).strip() == "cohort"
    )
    restored_with_it = frozenset(ref for ref in refs if ref is not None)
    validate_cohort_restorable(cohort, request_subject(request), restored_with_it=restored_with_it)


def _cohort_post_restore(context: RestoreContext, cohort: Any) -> None:
    _log_restore_activity(
        context,
        scope="Cohort",
        item_id=cohort.id,
        name=_first_non_blank(getattr(cohort, "name", None)) or "Untitled cohort",
        object_type="cohort",
    )


def _action_post_delete(context: DeletionContext, action: Any) -> None:
    _log_deletion_activity(
        context,
        scope="Action",
        item_id=action.id,
        name=_first_non_blank(getattr(action, "name", None)) or "Untitled action",
        object_type="action",
    )


def _action_post_restore(context: RestoreContext, action: Any) -> None:
    _log_restore_activity(
        context,
        scope="Action",
        item_id=action.id,
        name=_first_non_blank(getattr(action, "name", None)) or "Untitled action",
        object_type="action",
    )


def _hog_function_pre_delete(context: DeletionContext, hog_function: Any) -> None:
    hog_function.enabled = False


def _hog_function_pre_restore(context: RestoreContext, hog_function: Any) -> None:
    # A destination on a read-guarded internal event comes back disabled, so turning it on again goes through
    # the destinations API, which checks the event's read access. This path checks only the destination.
    events = (hog_function.filters or {}).get("events") or []
    event_ids = {event.get("id") for event in events if isinstance(event, dict)}
    hog_function.enabled = not (event_ids & INTERNAL_EVENT_READ_SCOPES.keys())


def _hog_function_post_delete(context: DeletionContext, hog_function: Any) -> None:
    _log_deletion_activity(
        context,
        scope="HogFunction",
        item_id=hog_function.id,
        name=_first_non_blank(getattr(hog_function, "name", None)) or "Untitled",
        object_type=humanize_hog_function_type(getattr(hog_function, "type", None)),
    )


def _hog_function_post_restore(context: RestoreContext, hog_function: Any) -> None:
    _log_restore_activity(
        context,
        scope="HogFunction",
        item_id=hog_function.id,
        name=_first_non_blank(getattr(hog_function, "name", None)) or "Untitled",
        object_type=humanize_hog_function_type(getattr(hog_function, "type", None)),
        extra_changes=[Change(type="HogFunction", action="changed", field="enabled", before=False, after=True)],
    )


def _feature_flag_post_delete(context: DeletionContext, feature_flag: Any) -> None:
    _log_deletion_activity(
        context,
        scope="FeatureFlag",
        item_id=feature_flag.id,
        name=_first_non_blank(getattr(feature_flag, "name", None), getattr(feature_flag, "key", None))
        or "Untitled feature flag",
        object_type="feature flag",
    )


def _feature_flag_pre_restore(context: RestoreContext, feature_flag: Any) -> None:
    from products.feature_flags.backend.facade.api import (
        validate_flag_restorable,  # noqa: PLC0415 — keeps the heavy dep off the import path
    )

    # The endpoint shows a ValidationError's message. It replaces a ValueError with its generic refusal.
    validate_flag_restorable(feature_flag.id, team_id=feature_flag.team_id)


def _feature_flag_post_restore(context: RestoreContext, feature_flag: Any) -> None:
    _log_restore_activity(
        context,
        scope="FeatureFlag",
        item_id=feature_flag.id,
        name=_first_non_blank(getattr(feature_flag, "name", None), getattr(feature_flag, "key", None))
        or "Untitled feature flag",
        object_type="feature flag",
    )


def register_core_file_system_types() -> None:
    register_file_system_type(
        "action",
        "actions",
        "Action",
        undo_message="Send PATCH /api/projects/@current/actions/{id} with deleted=false.",
    )
    register_post_delete_hook("action", _action_post_delete)
    register_post_restore_hook("action", _action_post_restore)

    register_file_system_type(
        "dashboard",
        "dashboards",
        "Dashboard",
        undo_message="Send PATCH /api/projects/@current/dashboards/{id} with deleted=false.",
    )
    register_post_delete_hook("dashboard", _dashboard_post_delete)
    register_post_restore_hook("dashboard", _dashboard_post_restore)

    register_file_system_type(
        "feature_flag",
        "feature_flags",
        "FeatureFlag",
        undo_message="Send PATCH /api/projects/@current/feature_flags/{id} with deleted=false.",
    )
    register_post_delete_hook("feature_flag", _feature_flag_post_delete)
    register_pre_restore_hook("feature_flag", _feature_flag_pre_restore)
    register_post_restore_hook("feature_flag", _feature_flag_post_restore)

    register_file_system_type(
        "insight",
        "product_analytics",
        "Insight",
        lookup_field="short_id",
        undo_message="Send PATCH /api/projects/@current/insights/{id} with deleted=false.",
    )
    register_post_delete_hook("insight", _insight_post_delete)
    register_post_delete_batch_hook("insight", _insights_post_delete)
    register_post_restore_hook("insight", _insight_post_restore)

    register_file_system_type(
        "session_recording_playlist",
        "replay",
        "SessionRecordingPlaylist",
        lookup_field="short_id",
        undo_message="Send PATCH /api/projects/@current/session_recordings/playlists/{id} with deleted=false.",
    )
    register_post_delete_hook("session_recording_playlist", _playlist_post_delete)
    register_post_restore_hook("session_recording_playlist", _playlist_post_restore)

    register_file_system_type(
        "cohort",
        "cohorts",
        "Cohort",
        undo_message="Send PATCH /api/projects/@current/cohorts/{id} with deleted=false.",
    )
    register_post_delete_hook("cohort", _cohort_post_delete)
    register_pre_restore_hook("cohort", _cohort_pre_restore)
    register_post_restore_hook("cohort", _cohort_post_restore)

    for hog_type in HOG_FUNCTION_TYPES:
        type_string = f"hog_function/{hog_type}"
        register_file_system_type(
            type_string,
            "cdp",
            "HogFunction",
            undo_message="Send PATCH /api/projects/@current/hog_functions/{id} with deleted=false.",
        )
        register_pre_delete_hook(type_string, _hog_function_pre_delete)
        register_pre_restore_hook(type_string, _hog_function_pre_restore)
        register_post_delete_hook(type_string, _hog_function_post_delete)
        register_post_restore_hook(type_string, _hog_function_post_restore)
