"""The last revision whose turbo-discover.js still selected tests, so the old side of a case can be reproduced.

B2 cut the selection code out of turbo-discover.js; the replay's old side runs each case's own revision, but the
tests that drive the old planner's helpers directly read them from this revision.
"""

import subprocess
from pathlib import Path

REVISION = (Path(__file__).parent / "OLD_PLANNER_REVISION").read_text().strip()
SCRIPTS = ("turbo-discover.js", "schema-impact.js", "hoglint-evidence.js")


def copy_old_scripts(repo_root: Path, target: Path) -> None:
    """Writes the old planner's scripts into `target`, read from REVISION in `repo_root`'s object database."""
    target.mkdir(parents=True, exist_ok=True)
    for script in SCRIPTS:
        blob = subprocess.run(
            ["git", "show", f"{REVISION}:.github/scripts/{script}"],
            cwd=repo_root,
            capture_output=True,
            check=True,
        ).stdout
        (target / script).write_bytes(blob)
