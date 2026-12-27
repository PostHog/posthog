import json
from pathlib import Path
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.board_specs.backend.facade.api import upgrade
from products.board_specs.backend.facade.contracts import CURRENT_SCHEMA_VERSION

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
