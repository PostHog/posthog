import json
from pathlib import Path

import pytest

from replay import Case, load_cases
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


def test_pack_writes_nothing_through_a_dangling_symlink(tmp_path: Path) -> None:
    graph = inline_graph()
    snapshot = {**graph, "units": {unit: {**entry, "watched": []} for unit, entry in graph["units"].items()}}
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    outside = tmp_path / "outside.json"
    (snapshots / f"{GraphSnapshots.digest(snapshot)}.json").symlink_to(outside)

    with pytest.raises(SnapshotError, match="is a symlink"):
        GraphSnapshots(snapshots).pack(graph)
    assert not outside.exists()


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


@pytest.mark.parametrize(
    "snapshot,message",
    [
        ("../escaped", "is not a sha256 hex digest"),
        (7, "is not a sha256 hex digest"),
        ("directory", "is missing"),
        ("not-json", "is unreadable"),
    ],
)
def test_a_snapshot_reference_that_names_no_snapshot_file_is_refused(
    tmp_path: Path, snapshot: object, message: str
) -> None:
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    (tmp_path / "escaped.json").write_text("{}")
    if snapshot in ("directory", "not-json"):
        digest = "a" * 64
        target = snapshots / f"{digest}.json"
        if snapshot == "directory":
            target.mkdir()
        else:
            target.write_text("{not json")
        snapshot = digest
    with pytest.raises(SnapshotError, match=message):
        GraphSnapshots(snapshots).expand({"snapshot": snapshot, "watched": {}})


def test_cases_outside_the_repo_read_the_snapshots_beside_their_folder(tmp_path: Path) -> None:
    graph = inline_graph()
    unit = next(iter(graph["units"]))
    graph["units"][unit]["isolated"] ^= True
    data = Case(CASES / "isolated_contract_queue.json").data
    data = CaseGraph(GraphSnapshots(tmp_path / "snapshots")).packed(
        {**data, "evidence": {**data["evidence"], GRAPH_FILE: graph}}
    )
    (tmp_path / "oracle").mkdir()
    (tmp_path / "oracle" / "case.json").write_text(json.dumps(data))
    [case] = load_cases([tmp_path / "oracle"])
    assert case.data["evidence"][GRAPH_FILE] == graph
