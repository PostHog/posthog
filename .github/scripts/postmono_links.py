# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Writes PostMono's links evidence: every tracked symlink under the given directories, with each repo path it runs
through.

The paths follow linkedPaths in .github/scripts/turbo-discover.js: each hop of the chain, the real location of the
link and of each hop (a symlinked directory on the way names a path that is not the link's own), and the real path
the chain ends at. A change to any of them reaches the link, so the evidence lists one pair per link and path.

    uv run --no-project .github/scripts/postmono_links.py --root . --base <sha> --under products/ --out links.json

The file carries a `base` stamp, the full SHA the caller diffs against, and a `head` stamp, the commit checked out at
--root. The reader reads the head tree only, so the base is the caller's to give.

A failed `git ls-files`, or a checkout whose HEAD git cannot resolve, exits nonzero and writes nothing, and PostMono
widens the plan for missing evidence. The file is written to a temporary name and then renamed, so a failed write
never leaves a partial file at --out.
"""

import os
import sys
import argparse
import subprocess
from pathlib import Path
from typing import Any

MAX_HOPS = 40
SYMLINK_MODE = "120000"
# The repo files this producer reads besides the diff and the links themselves. PostMono's producer registry reads
# this literal list by AST.
PRODUCER_INPUTS: list[str] = []


class LinkReader:
    def __init__(self, root: Path) -> None:
        self.root = str(root.absolute())
        self.real_root = os.path.realpath(self.root)

    def links(self, under: list[str]) -> list[str]:
        command = ["git", "ls-files", "-s", "-z", "--", *under]
        # Read as bytes: text mode would turn a carriage return in a path into a line feed.
        listing = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        links: list[str] = []
        for entry in listing.split("\0"):
            info, _, path = entry.partition("\t")
            if info.startswith(f"{SYMLINK_MODE} "):
                links.append(path)
        return links

    def _real_location(self, full: str) -> str | None:
        try:
            directory = os.path.realpath(os.path.dirname(full), strict=True)
        except OSError:
            # A deleted directory has no real location, and its text path is already in the list.
            return None
        return os.path.relpath(os.path.join(directory, os.path.basename(full)), self.real_root)

    def run_paths(self, link: str) -> list[str]:
        paths: list[str] = []
        current = os.path.join(self.root, link)
        real = self._real_location(current)
        if real is not None:
            paths.append(real)
        for _ in range(MAX_HOPS):
            if not os.path.islink(current):
                break
            # Resolved by text against the link's directory, so a dangling chain still names its deleted file.
            current = os.path.normpath(os.path.join(os.path.dirname(current), os.readlink(current)))
            paths.append(os.path.relpath(current, self.root))
            real = self._real_location(current)
            if real is not None:
                paths.append(real)
        try:
            paths.append(os.path.relpath(os.path.realpath(current, strict=True), self.real_root))
        except OSError:
            pass
        return [path for path in dict.fromkeys(paths) if path != link]

    def head(self) -> str:
        command = ["git", "rev-parse", "--verify", "HEAD^{commit}"]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()

    def evidence(self, under: list[str]) -> dict:
        # Every link counts, also one in a product without tests: turbo-discover.js kept only products with a
        # backend:test script, and those scripts are gone, so keeping all of them is the wider reading.
        links = self.links(under)
        pairs = [{"link": link, "target": target} for link in links for target in self.run_paths(link)]
        return {"format": 1, "links": pairs}


def stamped_writer(base: str, head: str) -> Any:
    # The envelope lives in PostMono's PostHog adapter, a standalone uv project whose module uses the standard
    # library only, so a path entry is enough to share it.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "postmono-posthog"))
    from postmono_posthog.evidence_file import StampedEvidenceWriter  # ty: ignore[unresolved-import]

    return StampedEvidenceWriter(base, head)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("."), help="the checkout to read")
    parser.add_argument("--base", required=True, help="the full SHA of the diff's base")
    parser.add_argument("--under", action="append", required=True, help="a directory whose symlinks count")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    reader = LinkReader(args.root)
    writer = stamped_writer(args.base, reader.head())
    writer.write(args.out, reader.evidence(args.under))


if __name__ == "__main__":
    main()
