import dataclasses
from datetime import date
from typing import ClassVar

from products.warehouse_sources.sources.sdk import frozen


@frozen
class AppStoreConnectHistoryCursor:
    cursor_kind: ClassVar[str] = "app_store_connect_history_backfill"

    plan_id: str = ""
    boundaries: dict[str, str] = dataclasses.field(default_factory=dict)
    snapshot_instances: dict[str, str] = dataclasses.field(default_factory=dict)
    pinned: bool = False
    completed: bool = False

    @property
    def pending(self) -> bool:
        return bool(self.plan_id) and not self.completed

    @property
    def phase(self) -> int:
        if self.completed:
            return 2
        return 1 if self.pinned else 0

    def boundary_dates(self) -> dict[str, date]:
        return {app_id: date.fromisoformat(boundary) for app_id, boundary in self.boundaries.items()}


def merge_history_cursors(
    current: AppStoreConnectHistoryCursor, candidate: AppStoreConnectHistoryCursor
) -> AppStoreConnectHistoryCursor:
    if candidate.plan_id != current.plan_id or candidate.phase <= current.phase:
        return current
    if current.pinned:
        return dataclasses.replace(
            candidate, boundaries=current.boundaries, snapshot_instances=current.snapshot_instances, pinned=True
        )
    return candidate
