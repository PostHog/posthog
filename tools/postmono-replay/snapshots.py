# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Keeps the graph evidence that many replay cases share in one snapshot file instead of in every case.

The graph evidence (hoglint-evidence.json) of a tree names every unit, whether it is isolated, and which unit imports
which. Only the watched lists depend on the diff, because the recorder trims them to the paths the diff can touch. A
generated or hand-written case therefore names a snapshot and keeps only its own watched lists:

    "graph_evidence": {"snapshot": "<sha256>", "watched": {"actions": ["products/actions/backend/logic/details.py"]}}

A snapshot is the graph file with every watched list empty, stored as `snapshots/<sha256>.json`. The digest is taken
over the parsed JSON, so a formatter pass over the file does not change it. Loading a case fails when its snapshot is
missing, no longer matches its digest, or keeps a watched list, so an edited snapshot cannot change what the replay
plans.

A generated case's `source.base` is public master plus the PostMono tooling, and `source.master` names that master
commit, so every case points at a commit in public history.

Recorded cases keep their evidence inline. A case written by oracle.py, simulate.py or record.py embeds the graph too;
pack a generated one into the snapshots folder beside its case folder before it is committed, which for the corpus
repo is:

    uv run --no-project tools/postmono-replay/snapshots.py pack --snapshots $CORPUS/postmono/snapshots \
        $CORPUS/postmono/oracle/new_case.json

replay.py reads a case folder's snapshots from the `snapshots/` folder beside it, so both must stay siblings.
"""

import re
import sys
import copy
import json
import hashlib
import argparse
from pathlib import Path
from typing import Any

GRAPH_FILE = "hoglint-evidence.json"
SNAPSHOT_DIR = Path(__file__).resolve().parent / "snapshots"
DIGEST = re.compile(r"[0-9a-f]{64}")


class SnapshotError(ValueError):
    pass


class GraphSnapshots:
    def __init__(self, directory: Path = SNAPSHOT_DIR) -> None:
        self.directory = directory

    @staticmethod
    def digest(graph: dict[str, Any]) -> str:
        canonical = json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def load(self, digest: Any) -> dict[str, Any]:
        # The digest comes from a case file and names a file, so anything but a digest could name a path elsewhere.
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise SnapshotError(f"graph snapshot {digest!r} is not a sha256 hex digest")
        path = self.directory / f"{digest}.json"
        if not path.is_file():
            raise SnapshotError(f"graph snapshot {digest} is missing from {self.directory}")
        try:
            graph = json.loads(path.read_text())
        except (OSError, ValueError, RecursionError) as error:
            raise SnapshotError(f"graph snapshot {path.name} is unreadable: {error}") from error
        if self.digest(graph) != digest:
            raise SnapshotError(f"graph snapshot {path.name} does not match its digest")
        units = graph.get("units") if isinstance(graph, dict) else None
        if not isinstance(units, dict) or not all(isinstance(entry, dict) for entry in units.values()):
            raise SnapshotError(f"graph snapshot {path.name} has no units table")
        # expand() puts back only the watched lists a case names, so a list left in the snapshot would reach every case.
        watched = sorted(unit for unit, entry in units.items() if entry.get("watched"))
        if watched:
            raise SnapshotError(f"graph snapshot {path.name} has watched paths for {', '.join(watched)}")
        return graph

    def expand(self, reference: dict[str, Any]) -> dict[str, Any]:
        """The graph file of a case: its snapshot with the case's own watched lists put back."""
        if not isinstance(reference, dict):
            raise SnapshotError(f"graph_evidence {reference!r} is not an object")
        graph = self.load(reference.get("snapshot"))
        watched: dict[str, list[str]] = reference.get("watched", {})
        if not isinstance(watched, dict):
            raise SnapshotError(f"graph snapshot {reference['snapshot']} watched lists are not an object")
        unknown = sorted(set(watched) - set(graph["units"]))
        if unknown:
            raise SnapshotError(f"graph snapshot {reference['snapshot']} has no unit {', '.join(unknown)}")
        for unit, paths in watched.items():
            graph["units"][unit]["watched"] = paths
        return graph

    def pack(self, graph: dict[str, Any]) -> dict[str, Any]:
        """The reference that stands for `graph`. Writes the snapshot when no case has used it yet."""
        units = graph.get("units")
        if not isinstance(units, dict) or not all(isinstance(entry.get("watched"), list) for entry in units.values()):
            raise SnapshotError(f"{GRAPH_FILE} has no watched list per unit, so it cannot be packed")
        snapshot = copy.deepcopy(graph)
        for entry in snapshot["units"].values():
            entry["watched"] = []
        digest = self.digest(snapshot)
        path = self.directory / f"{digest}.json"
        # The snapshot directory comes from a corpus checkout. A symlink entry there could point a write anywhere the
        # operator can write, and exists() is False for a dangling one.
        if path.is_symlink():
            raise SnapshotError(f"graph snapshot {path} is a symlink, so pack does not write or reuse it")
        if not path.exists():
            self.directory.mkdir(parents=True, exist_ok=True)
            try:
                with path.open("x") as file:
                    file.write(json.dumps(snapshot, indent=4, ensure_ascii=False) + "\n")
            except FileExistsError as error:
                raise SnapshotError(f"graph snapshot {path} appeared while pack wrote it") from error
        reference = {
            "snapshot": digest,
            "watched": {unit: entry["watched"] for unit, entry in units.items() if entry["watched"]},
        }
        if self.expand(reference) != graph:
            raise SnapshotError(f"{GRAPH_FILE} does not come back unchanged from snapshot {digest}")
        return reference


class CaseGraph:
    """Moves a case's graph evidence between the inline form and the snapshot form."""

    def __init__(self, snapshots: GraphSnapshots | None = None) -> None:
        self.snapshots = snapshots or GraphSnapshots()

    def expanded(self, data: dict[str, Any], name: str) -> dict[str, Any]:
        """The case with its graph inline, as every reader of `evidence` expects it."""
        reference = data.get("graph_evidence")
        if reference is None:
            return data
        evidence = dict(data.get("evidence", {}))
        if GRAPH_FILE in evidence:
            raise SnapshotError(f"{name}: names {GRAPH_FILE} both inline and as a snapshot")
        evidence[GRAPH_FILE] = self.snapshots.expand(reference)
        expanded = {key: value for key, value in data.items() if key != "graph_evidence"}
        return {**expanded, "evidence": evidence}

    def packed(self, data: dict[str, Any]) -> dict[str, Any]:
        """The case with its graph moved to a snapshot. A case with no inline graph comes back unchanged."""
        evidence = data.get("evidence", {})
        if evidence.get(GRAPH_FILE) is None:
            return data
        reference = self.snapshots.pack(evidence[GRAPH_FILE])
        packed: dict[str, Any] = {}
        for key, value in data.items():
            if key == "evidence":
                packed["graph_evidence"] = reference
                packed["evidence"] = {name: content for name, content in value.items() if name != GRAPH_FILE}
            else:
                packed[key] = value
        return packed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("pack", help="move the graph evidence of each case file into a snapshot, in place")
    pack.add_argument(
        "--snapshots",
        type=Path,
        default=SNAPSHOT_DIR,
        help="where the snapshots are written (default: this tool's snapshots/, for the hand-written cases)",
    )
    pack.add_argument("cases", nargs="+", type=Path)
    args = parser.parse_args()
    graph = CaseGraph(GraphSnapshots(args.snapshots))
    for path in args.cases:
        data = json.loads(path.read_text())
        packed = graph.packed(data)
        if packed is data:
            continue
        path.write_text(json.dumps(packed, ensure_ascii=False) + "\n")
        sys.stdout.write(f"{path}: graph -> {packed['graph_evidence']['snapshot']}\n")


if __name__ == "__main__":
    main()
