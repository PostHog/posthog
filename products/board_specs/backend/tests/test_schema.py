import json
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.board_specs.backend.facade.api import prepare, upgrade
from products.board_specs.backend.facade.contracts import (
    CURRENT_SCHEMA_VERSION,
    MAX_BOARD_DESCRIPTION_LENGTH,
    BoardSpecInvalid,
)

_FIXTURES = Path(__file__).parent / "fixtures"


class TestBoardSchemaUpgrade(SimpleTestCase):
    @parameterized.expand([(path.name,) for path in sorted(_FIXTURES.glob("dashboard_v2_board_schema_*.json"))])
    def test_a_stored_board_upgrades_to_the_current_schema_and_keeps_its_content(self, fixture: str) -> None:
        stored = json.loads((_FIXTURES / fixture).read_text())

        upgraded: dict[str, Any] = upgrade(stored)

        assert upgraded["version"] == CURRENT_SCHEMA_VERSION
        assert upgraded["aFieldFromANewerClient"] == {"kept": True}
        assert [tab["id"] for tab in upgraded["tabs"]] == [tab["id"] for tab in stored["tabs"]]
        tiles = upgraded["tabs"][0]["tiles"]
        assert [tile["id"] for tile in tiles] == ["t-stat", "t-shared", "s-more"]
        assert list(upgraded["panels"]) == ["shared-count"] and "widgets" not in upgraded
        nested = tiles[2]["panel"]["tiles"]
        assert all("panel" in tile and "widget" not in tile for tile in [*tiles, *nested])
        assert nested[0]["panel"]["config"] == {"text": "Hello"}


class TestBoardDescriptionLimit(SimpleTestCase):
    @parameterized.expand(
        [
            ("at_limit", "x" * MAX_BOARD_DESCRIPTION_LENGTH, False),
            ("over_limit", "x" * (MAX_BOARD_DESCRIPTION_LENGTH + 1), True),
            ("not_text", ["x" * (MAX_BOARD_DESCRIPTION_LENGTH + 1)], True),
        ]
    )
    def test_a_save_refuses_a_description_over_the_limit(self, _name: str, description: Any, refused: bool) -> None:
        spec: dict[str, Any] = {"version": CURRENT_SCHEMA_VERSION, "description": description, "tabs": []}

        if refused:
            with self.assertRaises(BoardSpecInvalid):
                prepare(spec)
        else:
            prepare(spec)
