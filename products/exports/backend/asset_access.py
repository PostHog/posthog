from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from django.db.models import Model

from posthog.models import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.authorization.backend.presentation.resources import resource_for_object
from products.exports.backend.facade.contracts import SourceAccess
from products.exports.backend.facade.exporters import is_product_export
from products.exports.backend.models.exported_asset import ExportedAsset
from products.exports.backend.source_access import ExportSourceAccess, export_source_accesses

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import UserAccessControl


def is_logs_query(source: object) -> bool:
    # Container nodes such as DataTableNode wrap the query they run under "source".
    while isinstance(source, dict):
        if source.get("kind") == "LogsQuery":
            return True
        source = source.get("source")
    return False


def can_view_logs(user_access_control: "UserAccessControl") -> bool:
    """Whether the user of `user_access_control` may view logs in its team."""
    return _can_view_resource(user_access_control, ResourceType.LOGS)


def can_view_object(user_access_control: "UserAccessControl", obj: Model) -> bool:
    """Whether the user of `user_access_control` may view `obj`, such as a dashboard or an insight."""
    return _can_view(user_access_control, resource_for_object(obj, team=user_access_control.team))


def _can_view_resource(user_access_control: "UserAccessControl", resource_type: ResourceType) -> bool:
    team = user_access_control.team
    if team is None:
        return False
    return _can_view(user_access_control, Resource(type=resource_type, project_id=team.pk))


def _can_view(user_access_control: "UserAccessControl", resource: Resource) -> bool:
    user = user_access_control.user
    # A synthetic principal has no user id; the SDK then reads the current request's principal.
    subject = Subject(user_id=user.pk) if isinstance(user, User) and user.pk is not None else None
    with authorization.authorization_session():
        authorization.reuse_current_rules(user_access_control)
        return authorization.check(resource=resource, action=Action.VIEW, subject=subject)


def can_user_view_exported_asset(
    asset: ExportedAsset,
    *,
    user_id: int | None,
    user_access_control: "UserAccessControl",
    source_access: Mapping[str, Mapping[tuple[int, str], SourceAccess]] | None = None,
) -> bool:
    """Whether a user may read an asset's content. Product exports are not covered: their owner authorizes them.

    `source_access` maps each context key to the access already resolved by the caller, per (team_id, source id).
    When it is given, no resolver is called.
    """
    export_context = asset.export_context or {}

    if not asset.is_session_recording_export and asset.created_by_id != user_id:
        return False

    if export_context.get("observation_id"):
        # Media a product owns and authorizes on its own endpoint. This endpoint checks the recording,
        # which is a weaker gate than the one the owner applies, and asset ids are guessable integers.
        return False

    # Both can be set on one asset, and the renderer prefers the insight, so checking only the
    # first non-null one would let an accessible dashboard authorize an inaccessible insight.
    for related in (asset.dashboard, asset.insight):
        if related is not None and not user_access_control.check_access_level_for_object(
            related, required_level="viewer"
        ):
            return False

    if is_logs_query(export_context.get("source")) and not can_view_logs(user_access_control):
        return False

    # Reached even when a dashboard or insight authorized above: an asset carrying both renders
    # the source too, so a viewable dashboard must not stand in for access to it.
    return (
        denied_source(
            export_context,
            team_id=asset.team_id,
            user_access_control=user_access_control,
            source_access=source_access,
            # Creating the export ran the same check, so retrieval must not be stricter than creation. Otherwise a
            # resource default below viewer 404s the very user who just took the screenshot, surfacing as an
            # "Export complete!" toast followed by a blank error page.
            allow_unknown=asset.created_by_id == user_id,
        )
        is None
    )


def _sources(export_context: Mapping[str, object], team_id: int) -> list[tuple[ExportSourceAccess, tuple[int, str]]]:
    return [
        (registration, (team_id, str(source_id)))
        for registration in export_source_accesses()
        if (source_id := export_context.get(registration.context_key))
    ]


def denied_source(
    export_context: Mapping[str, object],
    *,
    team_id: int,
    user_access_control: "UserAccessControl",
    allow_unknown: bool,
    source_access: Mapping[str, Mapping[tuple[int, str], SourceAccess]] | None = None,
) -> ExportSourceAccess | None:
    """The registered source in `export_context` the user may not view, or None when they may view them all.

    A source its product has no record of falls back to the team's default for the registered resource, so
    access is not fail-open, unless `allow_unknown` is set.
    """
    for registration, key in _sources(export_context, team_id):
        if source_access is not None:
            access = source_access.get(registration.context_key, {}).get(key, SourceAccess.UNKNOWN)
        else:
            access = registration.resolve([key], user_access_control).get(key, SourceAccess.UNKNOWN)
        if access == SourceAccess.UNKNOWN:
            allowed = allow_unknown or _can_view_resource(user_access_control, ResourceType(registration.resource))
        else:
            allowed = access == SourceAccess.ALLOWED
        if not allowed:
            return registration
    return None


def viewable_assets(
    assets: Iterable[ExportedAsset], *, user_id: int | None, user_access_control: "UserAccessControl"
) -> set[int]:
    """Ids of the assets a user may read, under the rules of can_user_view_exported_asset.

    Use this instead of calling can_user_view_exported_asset in a loop: it resolves each registered source once for
    all assets, so the cost does not grow with the number of assets. Product exports are never included, because their owning product authorizes them on its own endpoints.
    """
    candidates = [
        asset for asset in assets if not is_product_export(export_format=asset.export_format, kind=asset.export_kind)
    ]

    wanted: dict[ExportSourceAccess, set[tuple[int, str]]] = {}
    for asset in candidates:
        for registration, key in _sources(asset.export_context or {}, asset.team_id):
            wanted.setdefault(registration, set()).add(key)
    source_access = {
        registration.context_key: registration.resolve(keys, user_access_control)
        for registration, keys in wanted.items()
    }

    return {
        asset.id
        for asset in candidates
        if can_user_view_exported_asset(
            asset, user_id=user_id, user_access_control=user_access_control, source_access=source_access
        )
    }
