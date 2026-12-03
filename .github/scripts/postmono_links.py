# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Writes PostMono's links evidence: every tracked symlink under the given directories, with each repo path it runs
through.

The paths follow linkedPaths in .github/scripts/turbo-discover.js: each hop of the chain, the real location of the
link and of each hop (a symlinked directory on the way names a path that is not the link's own), and the real path
the chain ends at. A change to any of them reaches the link, so the evidence lists one pair per link and path.

    uv run --no-project .github/scripts/postmono_links.py --root . --under products/ --out links.json

The file carries a `head` stamp, the commit checked out at --root, when git can resolve it. The reader does not
know the diff's base, so it writes no `base` stamp.

A failed `git ls-files`, or a product manifest that is no regular file inside --root, exits nonzero and writes
nothing, and PostMono widens the plan for missing evidence. The file is written to a temporary name and then renamed, so a failed write never leaves a partial file at --out.
"""

import os
import json
import argparse
import tempfile
import subprocess
from pathlib import Path

MAX_HOPS = 40
SYMLINK_MODE = "120000"
PRODUCTS_DIR = "products/"
PRODUCT_PACKAGE_PREFIX = "@posthog/products-"
TEST_SCRIPT = "backend:test"


class ManifestError(Exception):
    pass


class LinkReader:
    def __init__(self, root: Path) -> None:
        self.root = str(root.absolute())
        self.real_root = os.path.realpath(self.root)

    def tested_products(self) -> set[str]:
        """The dashed product names whose package has a backend test script, as getAllProducts names them."""
        products: set[str] = set()
        for package_file in sorted(Path(self.root, PRODUCTS_DIR).glob("*/package.json")):
            # A checkout can commit the manifest as a symlink to a device or a FIFO outside the tree, where a read
            # would block.
            real = Path(os.path.realpath(package_file))
            if not real.is_relative_to(self.real_root) or not real.is_file():
                raise ManifestError(f"{package_file} is no regular file inside {self.root}")
            package = json.loads(real.read_text())
            name = package.get("name", "")
            if name.startswith(PRODUCT_PACKAGE_PREFIX) and TEST_SCRIPT in package.get("scripts", {}):
                products.add(name.removeprefix(PRODUCT_PACKAGE_PREFIX))
        return products

    def reaches_tests(self, link: str, tested: set[str]) -> bool:
        if not link.startswith(PRODUCTS_DIR):
            return True
        product, _, rest = link.removeprefix(PRODUCTS_DIR).partition("/")
        if not rest:
            return True
        return product.replace("_", "-") in tested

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

    def head(self) -> str | None:
        command = ["git", "rev-parse", "--verify", "HEAD^{commit}"]
        try:
            return subprocess.run(command, cwd=self.root, capture_output=True, text=True, check=True).stdout.strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    def evidence(self, under: list[str]) -> dict:
        tested = self.tested_products()
        links = [link for link in self.links(under) if self.reaches_tests(link, tested)]
        pairs = [{"link": link, "target": target} for link in links for target in self.run_paths(link)]
        evidence: dict = {"format": 1, "links": pairs}
        head = self.head()
        if head is not None:
            evidence["head"] = head
        return evidence


def write_atomically(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path("."), help="the checkout to read")
    parser.add_argument("--under", action="append", required=True, help="a directory whose symlinks count")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    evidence = LinkReader(args.root).evidence(args.under)
    write_atomically(args.out, json.dumps(evidence, indent=2) + "\n")


if __name__ == "__main__":
    main()
