"""Read, write and merge runtime test maps.

A runtime test map records which repository units each test file ran or read during a full backend run.
`tools/runtime_test_map_plugin.py` writes one record per pytest process. This module merges them:

    python tools/runtime_test_map.py merge --input DIR --output map.json.gz

A unit is `path::name`:

- a top-level function, a method or a class body, named by its qualified name;
- `<module>`, the code that runs when the module is imported;
- `<read>`, a file that is not Python, opened while the test ran;
- `<listdir>`, a directory whose entries the test listed.

Units that ran at startup, during collection or in session- and package-scoped fixtures are global,
because one test pays for them and every other test depends on them.
"""

from __future__ import annotations

import os
import sys
import gzip
import json
import argparse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

FORMAT_VERSION = 2
MODULE_UNIT = "<module>"
READ_UNIT = "<read>"
LISTDIR_UNIT = "<listdir>"


def normalized_unit(unit: str) -> str:
    path, separator, name = unit.partition("::")
    return f"{os.path.normpath(path)}{separator}{name}"


def write_record(
    path: Path,
    *,
    units: list[str],
    global_units: set[int],
    units_by_test_file: dict[str, set[int]],
    source_commit: str | None = None,
    recorded_at: str | None = None,
    missing_test_files: set[str] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "version": FORMAT_VERSION,
        "units": units,
        "global": sorted(global_units),
        "test_files": {test_file: sorted(ids) for test_file, ids in sorted(units_by_test_file.items())},
    }
    if source_commit is not None:
        payload["source_commit"] = source_commit
    if recorded_at is not None:
        payload["recorded_at"] = recorded_at
    if missing_test_files is not None:
        payload["missing_test_files"] = sorted(missing_test_files)
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        json.dump(payload, handle, separators=(",", ":"))


def read_record(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        payload: dict[str, Any] = json.load(handle)
    if payload.get("version") not in (1, FORMAT_VERSION):
        raise ValueError(f"{path}: unsupported record version {payload.get('version')!r}")
    return payload


def records_reads(record: dict[str, Any]) -> bool:
    return record.get("version") == FORMAT_VERSION


class RecordMerger:
    def __init__(self) -> None:
        self.unit_ids: dict[str, int] = {}
        self.global_units: set[int] = set()
        self.units_by_test_file: dict[str, set[int]] = {}
        self.versions: set[int] = set()

    def add(self, record: dict[str, Any]) -> None:
        self.versions.add(record["version"])
        remap = [self.unit_ids.setdefault(normalized_unit(unit), len(self.unit_ids)) for unit in record["units"]]
        self.global_units.update(remap[unit] for unit in record["global"])
        for test_file, ids in record["test_files"].items():
            self.units_by_test_file.setdefault(test_file, set()).update(remap[unit] for unit in ids)

    def write(
        self,
        path: Path,
        *,
        source_commit: str | None = None,
        recorded_at: str | None = None,
        missing_test_files: set[str] | None = None,
    ) -> None:
        if len(self.versions) > 1:
            raise ValueError(f"records mix format versions {sorted(self.versions)}")
        path.parent.mkdir(parents=True, exist_ok=True)
        write_record(
            path,
            units=sorted(self.unit_ids, key=self.unit_ids.__getitem__),
            global_units=self.global_units,
            units_by_test_file=self.units_by_test_file,
            source_commit=source_commit,
            recorded_at=recorded_at,
            missing_test_files=missing_test_files,
        )


def test_files_in_durations(durations_path: Path) -> set[str]:
    return {test_id.split("::", 1)[0] for test_id in json.loads(durations_path.read_text())}


def merge_command(args: argparse.Namespace) -> None:
    merger = RecordMerger()
    record_paths = sorted(Path(args.input).rglob("*.json.gz"))
    if not record_paths:
        raise SystemExit(f"no records under {args.input}")
    for record_path in record_paths:
        merger.add(read_record(record_path))
    summary: dict[str, Any] = {
        "records": len(record_paths),
        "units": len(merger.unit_ids),
        "global_units": len(merger.global_units),
        "test_files": len(merger.units_by_test_file),
    }
    missing_test_files = None
    if args.durations:
        expected = test_files_in_durations(Path(args.durations))
        missing_test_files = expected - merger.units_by_test_file.keys()
        summary["coverage"] = round(len(expected & merger.units_by_test_file.keys()) / max(len(expected), 1), 4)
    merger.write(
        Path(args.output),
        source_commit=args.source_commit,
        recorded_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        missing_test_files=missing_test_files,
    )
    sys.stdout.write(json.dumps(summary) + "\n")
    if summary.get("coverage", 1.0) < args.min_coverage:
        raise SystemExit(f"the records cover {summary['coverage']:.1%} of the timed test files")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    merge = commands.add_parser("merge", help="Merge per-process records into one map")
    merge.add_argument("--input", required=True, help="Directory that holds the per-process records")
    merge.add_argument("--output", required=True, help="Path of the merged map (.json.gz)")
    merge.add_argument(
        "--durations", help="A .test_durations file; exit nonzero after writing a map that misses too many of its files"
    )
    merge.add_argument("--source-commit", help="Commit the records were recorded on, stored in the map")
    merge.add_argument("--min-coverage", type=float, default=0.95, help="Share of timed test files the map must hold")
    merge.set_defaults(handler=merge_command)
    args = parser.parse_args()
    args.handler(args)


if __name__ == "__main__":
    main()
