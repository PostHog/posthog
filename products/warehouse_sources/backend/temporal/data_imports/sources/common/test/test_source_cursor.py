from collections.abc import Mapping
from typing import Any, ClassVar

import pytest
from unittest.mock import MagicMock

from parameterized import parameterized

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.sources.common.cursor import (
    CursorSource,
    SourceCursorManager,
    build_cursor_manager,
    merge_cursor_payloads,
)


@frozen
class _OffsetsCursor:
    cursor_kind: ClassVar[str] = "offsets"

    offsets: dict[str, int]


class _OffsetsSource(CursorSource[_OffsetsCursor]):
    def cursor_class(self) -> type[_OffsetsCursor]:
        return _OffsetsCursor

    def merge_cursors(self, current: _OffsetsCursor, candidate: _OffsetsCursor) -> _OffsetsCursor:
        merged = dict(current.offsets)
        for partition, offset in candidate.offsets.items():
            merged[partition] = max(offset, merged.get(partition, offset))
        return _OffsetsCursor(offsets=merged)

    def cursor_from_legacy(self, sync_type_config: Mapping[str, Any]) -> _OffsetsCursor | None:
        legacy = sync_type_config.get("legacy_offsets")
        return _OffsetsCursor(offsets=legacy) if legacy is not None else None


class _ActiveWhileStoredSource(_OffsetsSource):
    def cursor_active(self, stored: _OffsetsCursor | None) -> bool:
        return stored is not None


def _manager(sync_type_config: dict[str, Any] | None) -> SourceCursorManager[_OffsetsCursor]:
    return SourceCursorManager.from_sync_type_config(_OffsetsSource(), sync_type_config, MagicMock())


class TestSourceCursorManager:
    @parameterized.expand(
        [
            ("no_config_means_a_rebuild", None, None),
            ("empty_config", {}, None),
            ("stored_cursor", {"source_cursor": {"kind": "offsets", "data": {"offsets": {"0": 5}}}}, {"0": 5}),
            (
                "unknown_fields_from_a_newer_deploy_are_dropped",
                {"source_cursor": {"kind": "offsets", "data": {"offsets": {"0": 5}, "added_later": 1}}},
                {"0": 5},
            ),
            ("cursor_of_another_kind", {"source_cursor": {"kind": "postgres_xmin", "data": {"offsets": {}}}}, None),
            ("cursor_missing_a_field", {"source_cursor": {"kind": "offsets", "data": {}}}, None),
            ("malformed_payload", {"source_cursor": "not-a-mapping"}, None),
            ("legacy_keys_when_no_cursor", {"legacy_offsets": {"0": 3}}, {"0": 3}),
            (
                "stored_cursor_wins_over_legacy_keys",
                {"source_cursor": {"kind": "offsets", "data": {"offsets": {"0": 5}}}, "legacy_offsets": {"0": 3}},
                {"0": 5},
            ),
        ]
    )
    def test_load(self, _name: str, sync_type_config: dict[str, Any] | None, expected: dict[str, int] | None) -> None:
        loaded = _manager(sync_type_config).load()
        assert (loaded.offsets if loaded is not None else None) == expected

    @parameterized.expand(
        [
            ("no_stored_cursor_takes_the_candidate", None, {"0": 1, "1": 7}),
            ("stage_merges_against_the_stored_cursor", {"0": 5, "1": 2}, {"0": 5, "1": 7}),
        ]
    )
    def test_stage(self, _name: str, stored: dict[str, int] | None, expected: dict[str, int]) -> None:
        config = None if stored is None else {"source_cursor": {"kind": "offsets", "data": {"offsets": stored}}}
        manager = _manager(config)

        manager.stage(_OffsetsCursor(offsets={"0": 1, "1": 7}))

        assert manager.staged_payload() == {"kind": "offsets", "data": {"offsets": expected}}

    def test_nothing_staged_has_no_payload(self) -> None:
        assert _manager({}).staged_payload() is None

    def test_promotion_merges_against_the_latest_stored_cursor(self) -> None:
        current = {"kind": "offsets", "data": {"offsets": {"0": 20, "1": 5}}}
        older_staged = {"kind": "offsets", "data": {"offsets": {"0": 10, "2": 7}}}

        assert merge_cursor_payloads(_OffsetsSource(), current, older_staged, MagicMock()) == {
            "kind": "offsets",
            "data": {"offsets": {"0": 20, "1": 5, "2": 7}},
        }

    @parameterized.expand(
        [
            ("always_active_source_without_a_cursor", _OffsetsSource(), None, True),
            ("source_without_an_active_cursor", _ActiveWhileStoredSource(), None, False),
            (
                "source_with_an_active_cursor",
                _ActiveWhileStoredSource(),
                {"source_cursor": {"kind": "offsets", "data": {"offsets": {"0": 5}}}},
                True,
            ),
        ]
    )
    def test_a_run_gets_a_cursor_manager_only_while_the_cursor_is_active(
        self, _name: str, source: _OffsetsSource, sync_type_config: dict[str, Any] | None, expected: bool
    ) -> None:
        assert (build_cursor_manager(source, sync_type_config, MagicMock()) is not None) is expected

    def test_get_cursor_manager_requires_a_manager_on_the_inputs(self) -> None:
        with pytest.raises(ValueError):
            _OffsetsSource().get_cursor_manager(MagicMock(source_cursor=None))
