from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from posthog.models import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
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
    team = user_access_control.team
    if team is None:
        return False
    user = user_access_control.user
    # A synthetic principal has no user id; the SDK then reads the current request's principal.
    subject = Subject(user_id=user.pk) if isinstance(user, User) and user.pk is not None else None
    with authorization.authorization_session():
        authorization.reuse_current_rules(user_access_control)
        return authorization.check(
            resource=Resource(type=ResourceType.LOGS, project_id=team.pk), action=Action.VIEW, subject=subject
        )


def can_user_view_exported_asset(
    asset: ExportedAsset,
    *,
    user_id: int | None,
    user_access_control: "UserAccessControl",
    source_access: Mapping[tuple[str, int, str], SourceAccess] | None = None,
) -> bool:
    """Whether a user may read an asset's content. Product exports are not covered: their owner authorizes them.

    `source_access` maps (context key, team_id, source id) to the access already resolved by the caller. When it
    is given, no resolver is called.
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
    for registration in export_source_accesses():
        source_id = export_context.get(registration.context_key)
        if not source_id:
            continue
        key = (asset.team_id, str(source_id))
        if source_access is not None:
            access = source_access.get((registration.context_key, *key), SourceAccess.UNKNOWN)
        else:
            access = registration.resolve([key], user_access_control).get(key, SourceAccess.UNKNOWN)
        if not _source_viewable(
            registration, access, asset=asset, user_id=user_id, user_access_control=user_access_control
        ):
            return False
    return True


def _source_viewable(
    registration: ExportSourceAccess,
    access: SourceAccess,
    *,
    asset: ExportedAsset,
    user_id: int | None,
    user_access_control: "UserAccessControl",
) -> bool:
    if access == SourceAccess.ALLOWED:
        return True
    if access == SourceAccess.DENIED:
        return False
    # No record to run object-level access against: still enforce the team's resource default for other
    # users, so detail and content are not fail-open. The creator is exempt from this fallback only, because
    # creating the export ran the same check, so retrieval must not be stricter than creation. Otherwise a
    # resource default below viewer 404s the very user who just took the screenshot, surfacing as an
    # "Export complete!" toast followed by a blank error page.
    if asset.created_by_id == user_id:
        return True
    return user_access_control.check_access_level_for_resource(registration.resource, required_level="viewer")


def viewable_assets(
    assets: Iterable[ExportedAsset], *, user_id: int | None, user_access_control: "UserAccessControl"
) -> set[int]:
    """Ids of the assets a user may read, under the rules of can_user_view_exported_asset.

    Use this instead of calling can_user_view_exported_asset in a loop: it resolves each registered source once for all
    assets, so the cost does not grow with the number of assets. Product exports are
    never included, because their owning product authorizes them on its own endpoints.
    """
    candidates = [
        asset for asset in assets if not is_product_export(export_format=asset.export_format, kind=asset.export_kind)
    ]

    source_access: dict[tuple[str, int, str], SourceAccess] = {}
    for registration in export_source_accesses():
        wanted = {
            (asset.team_id, str(source_id))
            for asset in candidates
            if (source_id := (asset.export_context or {}).get(registration.context_key))
        }
        if wanted:
            resolved = registration.resolve(wanted, user_access_control)
            source_access.update({(registration.context_key, *key): access for key, access in resolved.items()})

    return {
        asset.id
        for asset in candidates
        if can_user_view_exported_asset(
            asset, user_id=user_id, user_access_control=user_access_control, source_access=source_access
        )
    }
