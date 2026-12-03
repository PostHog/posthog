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


@pytest.mark.parametrize("damage", ["edited", "deleted", "watched"])
def test_a_case_with_a_damaged_snapshot_does_not_load(tmp_path: Path, damage: str) -> None:
    snapshots = GraphSnapshots(tmp_path / "snapshots")
    data = CaseGraph(snapshots).packed(Case(CASES / "isolated_contract_queue.json").data)
    snapshot = tmp_path / "snapshots" / f"{data['graph_evidence']['snapshot']}.json"
    graph = json.loads(snapshot.read_text())
    unit = next(iter(graph["units"]))
    if damage == "edited":
        graph["units"][unit]["isolated"] ^= True
        snapshot.write_text(json.dumps(graph))
    elif damage == "watched":
        graph["units"][unit]["watched"] = ["products/example/backend/facade/api.py"]
        digest = GraphSnapshots.digest(graph)
        (tmp_path / "snapshots" / f"{digest}.json").write_text(json.dumps(graph))
        data["graph_evidence"] = {"snapshot": digest, "watched": {}}
    else:
        snapshot.unlink()
    with pytest.raises(SnapshotError):
        CaseGraph(snapshots).expanded(data, "case.json")
