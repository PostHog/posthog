import json
from pathlib import Path

import pytest

from replay import Case
from snapshots import GRAPH_FILE, CaseGraph, GraphSnapshots, SnapshotError

CASES = Path(__file__).parent.parent / "cases"


def inline_graph() -> dict:
    return Case(CASES / "isolated_contract_queue.json").data["evidence"][GRAPH_FILE]


def test_a_packed_graph_comes_back_unchanged(tmp_path: Path) -> None:
    graph = inline_graph()
    graph["units"][next(iter(graph["units"]))]["watched"] = ["products/example/backend/facade/api.py"]
    snapshots = GraphSnapshots(tmp_path)
    reference = snapshots.pack(graph)
    assert snapshots.expand(reference) == graph
    assert [path.name for path in tmp_path.iterdir()] == [f"{reference['snapshot']}.json"]


@pytest.mark.parametrize("damage", ["edited", "deleted"])
def test_a_case_whose_snapshot_changed_or_went_missing_does_not_load(tmp_path: Path, damage: str) -> None:
    snapshots = GraphSnapshots(tmp_path / "snapshots")
    data = CaseGraph(snapshots).packed(Case(CASES / "isolated_contract_queue.json").data)
    snapshot = tmp_path / "snapshots" / f"{data['graph_evidence']['snapshot']}.json"
    if damage == "edited":
        graph = json.loads(snapshot.read_text())
        graph["units"][next(iter(graph["units"]))]["isolated"] ^= True
        snapshot.write_text(json.dumps(graph))
    else:
        snapshot.unlink()
    with pytest.raises(SnapshotError):
        CaseGraph(snapshots).expanded(data, "case.json")
