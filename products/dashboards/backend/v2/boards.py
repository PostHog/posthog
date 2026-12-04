"""Saved `dashboard-v2` boards: one row per board, holding the whole document.

Validation is permissive on purpose. A save is refused only when the document is not at a schema version this code
can read, or is over `MAX_BOARD_SPEC_BYTES`. The scene validates each tile when it renders, so a broken tile still
saves and shows as an error tile instead of blocking the whole board.
"""

import json
from collections.abc import Callable
from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Q

from posthog.dataclasses import frozen
from posthog.paging import Page, PageRequest
from posthog.scopes.catalog import APIScopeObject

from products.board_specs.backend.facade.api import folder_of, prepare, tags_of, title_of, upgrade
from products.board_specs.backend.facade.contracts import BoardSpecInvalid
from products.dashboards.backend.facade.contracts import (
    BoardDetail,
    BoardListAccess,
    BoardNotFound,
    BoardPanelAccessDenied,
    BoardReadOnly,
    BoardSummary,
    BoardUidTaken,
    BoardVersionConflict,
    BoardVersionNotFound,
    BoardVersionSummary,
)
from products.dashboards.backend.facade.enums import BoardManagedBy
from products.dashboards.backend.models.dashboard_v2_board import DashboardV2Board, DashboardV2BoardVersion

# Each version holds a whole document of up to `MAX_BOARD_SPEC_BYTES`, so history is capped per board to keep its
# storage bounded however often the board is saved or restored.
MAX_BOARD_VERSIONS = 50

# Panel types that show one product's data, and the access resource that gates them, as v1 widgets' registry does.
PANEL_PRODUCT_ACCESS = {"session_recordings": "session_recording"}
# Query kinds that read one product's data. The save gate also checks these, because the server doesn't validate a
# panel's `type`, so a recordings query under any other type would otherwise skip the gate.
QUERY_KIND_PRODUCT_ACCESS: dict[str, APIScopeObject] = {"RecordingsQuery": "session_recording"}

CanAccess = Callable[[str], bool]


@frozen
class _GatedTile:
    product: str
    # The tile's id and panel as canonical JSON, so comparing two documents is a set lookup.
    key: str


def _gated_panels(spec: Any) -> set[_GatedTile]:
    shared = spec.get("panels") if isinstance(spec, dict) else None
    shared = shared if isinstance(shared, dict) else {}
    found: set[_GatedTile] = set()
    # Shared panels are checked on their own too, so a tile can't hide one behind its own `type` or a chain of refs.
    for key, content in shared.items():
        product = _panel_product(content) if isinstance(content, dict) else None
        if product:
            found.add(
                _GatedTile(product=product, key=json.dumps(["panels", key, content], sort_keys=True, default=str))
            )
    # Tiles nest inside sections, so the whole document is walked.
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        stack.extend(node.values())
        panel = node.get("panel")
        if not isinstance(panel, dict):
            continue
        # A saved tile can point at a panel in the document's `panels` instead of carrying it.
        ref = panel.get("ref")
        if isinstance(ref, str) and isinstance(shared.get(ref), dict):
            panel = {**shared[ref], **panel}
        product = _panel_product(panel)
        if product:
            found.add(_GatedTile(product=product, key=json.dumps([node.get("id"), panel], sort_keys=True, default=str)))
    return found


def _panel_product(panel: dict[str, Any]) -> str | None:
    panel_type = panel.get("type")
    if isinstance(panel_type, str) and panel_type in PANEL_PRODUCT_ACCESS:
        return PANEL_PRODUCT_ACCESS[panel_type]
    stack: list[Any] = [panel]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            kind = node.get("kind")
            if isinstance(kind, str) and kind in QUERY_KIND_PRODUCT_ACCESS:
                return QUERY_KIND_PRODUCT_ACCESS[kind]
            stack.extend(node.values())
    return None


def _check_panel_access(old_spec: Any, new_spec: Any, can_access: CanAccess) -> None:
    """Refuse a save that adds or changes a gated tile the user can't access. Tiles they leave alone keep saving."""
    # Rows saved before a schema upgrade are compared upgraded, or every untouched gated tile would read as changed.
    try:
        old = _gated_panels(upgrade(old_spec)) if old_spec is not None else set()
    except BoardSpecInvalid:
        old = _gated_panels(old_spec)
    for product in sorted({tile.product for tile in _gated_panels(new_spec) - old}):
        if not can_access(product):
            # Deferred: the widget catalog imports the dashboards facade, which imports this module.
            from products.dashboards.backend.widget_catalog import (  # noqa: PLC0415
                get_widget_product_access_denied_message,
            )

            raise BoardPanelAccessDenied(product, get_widget_product_access_denied_message(product))


def _live(team_id: int):
    return DashboardV2Board.objects.for_team(team_id).filter(deleted=False)


def _summary_fields(board: DashboardV2Board) -> dict[str, Any]:
    return {
        "id": board.id,
        "team_id": board.team_id,
        "uid": board.uid,
        "title": board.title,
        "tags": board.tags,
        "folder": board.folder,
        "version": board.version,
        "managed_by": BoardManagedBy(board.managed_by),
        "template_id": board.template_id,
        "template_version": board.template_version,
        "created_at": board.created_at,
        "created_by_id": board.created_by_id,
        "last_modified_at": board.last_modified_at,
        "last_modified_by_id": board.last_modified_by_id,
    }


def _detail(board: DashboardV2Board) -> BoardDetail:
    # A row saved before a schema upgrade existed is upgraded here, on every read, until it is next saved.
    try:
        spec = upgrade(board.spec)
    except BoardSpecInvalid:
        # Saved by a newer release that was rolled back. The client shows what it can of it.
        spec = board.spec
    return BoardDetail(**_summary_fields(board), spec=spec)


def _row_ids(ids: frozenset[str]) -> list[UUID]:
    # Rules under the `dashboard` resource also name classic dashboards by integer id. Those are not boards.
    row_ids = []
    for value in ids:
        try:
            row_ids.append(UUID(value))
        except ValueError:
            continue
    return row_ids


def _visible(rows, access: BoardListAccess | None):
    if access is None:
        return rows
    own = Q(created_by_id=access.viewer_id)
    if access.only_allowed:
        return rows.filter(Q(id__in=_row_ids(access.allowed_ids)) | own)
    if access.blocked_ids:
        return rows.exclude(Q(id__in=_row_ids(access.blocked_ids)) & ~own)
    return rows


def list_boards(team_id: int, page: PageRequest, access: BoardListAccess | None) -> Page[BoardSummary]:
    rows = _visible(_live(team_id).defer("spec").order_by("-last_modified_at"), access)
    count = rows.count()
    results = [BoardSummary(**_summary_fields(row)) for row in rows[page.offset : page.offset + page.limit]]
    return Page(results=results, count=count)


def hidden_board_ids(team_id: int, access: BoardListAccess) -> list[str]:
    # Deleted boards count too, so their earlier activity stays hidden after a delete.
    boards = DashboardV2Board.objects.for_team(team_id)
    visible = _visible(boards, access).values_list("id", flat=True)
    return [str(board_id) for board_id in boards.exclude(id__in=visible).values_list("id", flat=True)]


def get_board(team_id: int, uid: str) -> BoardDetail:
    board = _live(team_id).filter(uid=uid).first()
    if board is None:
        raise BoardNotFound(uid)
    return _detail(board)


def _record_version(board: DashboardV2Board, user_id: int | None, message: str) -> None:
    DashboardV2BoardVersion.objects.for_team(board.team_id).create(
        team_id=board.team_id,
        board=board,
        version=board.version,
        spec=board.spec,
        message=message,
        created_by_id=user_id,
    )
    DashboardV2BoardVersion.objects.for_team(board.team_id).filter(
        board=board, version__lte=board.version - MAX_BOARD_VERSIONS
    ).delete()


def create_board(team_id: int, user_id: int, spec: dict[str, Any], *, can_access: CanAccess) -> BoardDetail:
    spec = prepare(spec)
    _check_panel_access(None, spec, can_access)
    with transaction.atomic():
        board = DashboardV2Board.objects.for_team(team_id).create(
            team_id=team_id,
            spec=spec,
            title=title_of(spec),
            tags=tags_of(spec),
            folder=folder_of(spec),
            created_by_id=user_id,
            last_modified_by_id=user_id,
        )
        _record_version(board, user_id, "")
    return _detail(board)


def update_board(
    team_id: int,
    uid: str,
    user_id: int,
    spec: dict[str, Any],
    base_version: int | None,
    message: str = "",
    *,
    can_access: CanAccess,
) -> BoardDetail:
    spec = prepare(spec)
    with transaction.atomic():
        board = _locked_native(team_id, uid)
        _check_panel_access(board.spec, spec, can_access)
        _save(board, user_id, spec, base_version, message)
    return _detail(board)


def restore_board(
    team_id: int, uid: str, user_id: int, version: int, base_version: int | None, *, can_access: CanAccess
) -> BoardDetail:
    with transaction.atomic():
        board = _locked_native(team_id, uid)
        old = DashboardV2BoardVersion.objects.for_team(team_id).filter(board=board, version=version).first()
        if old is None:
            raise BoardVersionNotFound(version)
        restored = prepare(old.spec)
        _check_panel_access(board.spec, restored, can_access)
        _save(board, user_id, restored, base_version, f"Restored version {version}")
    return _detail(board)


def list_versions(team_id: int, uid: str, page: PageRequest) -> Page[BoardVersionSummary]:
    board = _live(team_id).filter(uid=uid).only("id").first()
    if board is None:
        raise BoardNotFound(uid)
    rows = DashboardV2BoardVersion.objects.for_team(team_id).filter(board=board).defer("spec").order_by("-version")
    count = rows.count()
    results = [
        BoardVersionSummary(
            version=row.version, message=row.message, created_at=row.created_at, created_by_id=row.created_by_id
        )
        for row in rows[page.offset : page.offset + page.limit]
    ]
    return Page(results=results, count=count)


def _locked_native(team_id: int, uid: str) -> DashboardV2Board:
    board = _live(team_id).select_for_update().filter(uid=uid).first()
    if board is None:
        raise BoardNotFound(uid)
    if board.managed_by != BoardManagedBy.NATIVE:
        raise BoardReadOnly(uid)
    return board


def _save(board: DashboardV2Board, user_id: int, spec: dict[str, Any], base_version: int | None, message: str) -> None:
    if base_version is not None and board.version != base_version:
        raise BoardVersionConflict(current_version=board.version, base_version=base_version)
    versions = DashboardV2BoardVersion.objects.for_team(board.team_id)
    if not versions.filter(board=board, version=board.version).exists():
        # A board saved before history was recorded has no row for its current document. Keep it before replacing it.
        _record_version(board, board.last_modified_by_id, "")
    board.spec = spec
    board.title = title_of(spec)
    board.tags = tags_of(spec)
    board.folder = folder_of(spec)
    # The row is locked, so no other save can move the version between this read and the write.
    board.version += 1
    board.last_modified_by_id = user_id
    board.save(update_fields=["spec", "title", "tags", "folder", "version", "last_modified_by", "last_modified_at"])
    _record_version(board, user_id, message)


def delete_board(team_id: int, uid: str, user_id: int) -> None:
    with transaction.atomic():
        board = _locked_native(team_id, uid)
        board.deleted = True
        board.last_modified_by_id = user_id
        board.save(update_fields=["deleted", "last_modified_by", "last_modified_at"])


def get_deleted_board(team_id: int, uid: str) -> BoardDetail:
    # A deleted board frees its uid, so several deleted rows can share one. Undo targets the newest.
    board = (
        DashboardV2Board.objects.for_team(team_id).filter(uid=uid, deleted=True).order_by("-last_modified_at").first()
    )
    if board is None:
        raise BoardNotFound(uid)
    return _detail(board)


def undelete_board(team_id: int, uid: str, board_id: UUID, user_id: int) -> BoardDetail:
    try:
        with transaction.atomic():
            board = (
                DashboardV2Board.objects.for_team(team_id)
                .select_for_update()
                .filter(id=board_id, uid=uid, deleted=True)
                .first()
            )
            if board is None:
                raise BoardNotFound(uid)
            board.deleted = False
            board.last_modified_by_id = user_id
            board.save(update_fields=["deleted", "last_modified_by", "last_modified_at"])
    except IntegrityError:
        raise BoardUidTaken(uid)
    return _detail(board)
