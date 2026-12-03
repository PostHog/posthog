# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Shows every file whose class differs between a hand-written policy and a model built by discovery.

The proof that discovery ports a hand-written policy: both are read through the core's own ConfigReader, and every
path is classed by each rule the planner applies to one file (starts, admitted, start-only, joins, test, model, data,
shared, run_all, each [[inputs]] row, each evidence trigger, each suite's empty_ok lists). The paths are every
tracked file plus every path a replay case's diff names, so deleted and historical files count too. Cases and their
snapshots are read the way replay.py reads them, so the corpus checkout ($CORPUS) works as a --cases folder.

    uv run --no-project tools/postmono-replay/model_diff.py --policy <b1 postmono.toml> --model model.json \
        --cases tools/postmono-replay/cases \
        --cases $CORPUS/postmono/oracle --cases $CORPUS/postmono/recorded

Exit 0 means no file differs; every difference is printed with the classes on each side.
"""

import sys
import json
import argparse
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "postmono"))

from postmono.config import Config, ConfigReader  # noqa: E402
from replay import snapshots_beside  # noqa: E402
from snapshots import CaseGraph  # noqa: E402


class FileClasses:
    def __init__(self, config: Config) -> None:
        self.config = config

    def of(self, file: str) -> tuple[str, ...]:
        config = self.config
        checks = {
            "starts": config.starts(file),
            "admitted": config.admits(file),
            "start_only": config.start_only.match(file),
            "runtime": config.runtime.match(file),
            "joins": config.joins.match(file),
            "joins_always": config.joins_always.match(file),
            "joins_with_shared": config.joins_with_shared.match(file),
            "test": config.tests.match(file),
            "model": config.models.match(file),
            "data": config.data.match(file),
            "tests_beside": config.tests_beside.match(file),
            "shared": config.shared.match(file),
            "run_all": config.run_all.match(file),
        }
        for rule in config.inputs:
            checks[f"input:{','.join(rule.units)}"] = rule.paths.match(file)
        for source in config.evidence:
            checks[f"trigger:{source.name}"] = source.triggers.match(file)
        for suite in config.suites:
            checks[f"empty_ok:{suite.id}"] = suite.empty_ok.match(file)
            checks[f"empty_ok_beside:{suite.id}"] = suite.empty_ok_beside.match(file)
        return tuple(name for name, matched in checks.items() if matched)


def tracked_files(root: Path) -> set[str]:
    output = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True).stdout
    return {path for path in output.split("\0") if path}


def case_files(directories: list[Path]) -> set[str]:
    files: set[str] = set()
    for directory in directories:
        graph = CaseGraph(snapshots_beside(directory))
        for path in sorted(directory.rglob("*.json")):
            case = graph.expanded(json.loads(path.read_text()), path.name)
            for line in case.get("diff", []):
                files.add(line.split("\t", 1)[1])
    return files


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--policy", type=Path, required=True, help="the hand-written policy file")
    parser.add_argument("--model", type=Path, required=True, help="the model discovery built")
    parser.add_argument("--cases", type=Path, action="append", default=[], help="a directory of replay cases")
    args = parser.parse_args()
    hand = FileClasses(ConfigReader(args.policy).read())
    built = FileClasses(ConfigReader(args.model).read_model())
    files = sorted(tracked_files(REPO_ROOT) | case_files(args.cases))
    differing = 0
    for file in files:
        before, after = set(hand.of(file)), set(built.of(file))
        if before == after:
            continue
        differing += 1
        lost = ", ".join(sorted(before - after)) or "-"
        gained = ", ".join(sorted(after - before)) or "-"
        sys.stdout.write(f"{file}: lost {lost}; gained {gained}\n")
    sys.stdout.write(f"{differing} of {len(files)} files differ\n")
    sys.exit(1 if differing else 0)


if __name__ == "__main__":
    main()
