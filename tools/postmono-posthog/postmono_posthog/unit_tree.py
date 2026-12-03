"""R8: the directory that holds the units, and what sits loose in it."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from postmono_posthog.workflow import DiscoveryError

SYMLINK_MODE = "120000"


@dataclass(frozen=True)
class UnitTree:
    # The directory every unit sits directly in, for `[units] glob = "<parent>/*"`.
    parent: str
    # The repo paths that the tracked symlinks directly in `parent` point to.
    link_targets: tuple[str, ...]


class UnitTreeReader:
    """Reads the unit parent from the unit glob, and resolves every tracked symlink that sits directly in it.

    A file directly in the parent belongs to no unit and loads for all of them, and so does whatever a link there
    points to.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def read(self, unit_glob: str) -> UnitTree:
        parent, separator, star = unit_glob.rpartition("/")
        if not separator or star != "*" or not parent or any(mark in parent for mark in "*?[{"):
            raise DiscoveryError(f"[units] glob {unit_glob!r} is not <directory>/*")
        targets: list[str] = []
        for path in self._links_in(parent):
            target = self._resolve(path)
            targets.extend([target, f"{target}/**"])
        return UnitTree(parent=parent, link_targets=tuple(sorted(set(targets))))

    def _links_in(self, parent: str) -> list[str]:
        command = ["git", "ls-files", "-s", "-z", "--", f"{parent}/"]
        try:
            # Read as bytes: text mode would turn a carriage return in a path into a line feed.
            output = subprocess.run(command, cwd=self.root, capture_output=True, check=True).stdout.decode("utf-8")
        except (OSError, subprocess.CalledProcessError) as error:
            raise DiscoveryError(f"cannot list {parent}/: {error}") from error
        links: list[str] = []
        for entry in output.split("\0"):
            if not entry:
                continue
            metadata, _, path = entry.partition("\t")
            if metadata.split(" ")[0] == SYMLINK_MODE and PurePosixPath(path).parent.as_posix() == parent:
                links.append(path)
        return links

    def _resolve(self, link: str) -> str:
        try:
            target = os.readlink(self.root / link)
        except OSError as error:
            raise DiscoveryError(f"cannot read the symlink {link}: {error}") from error
        resolved = os.path.normpath(os.path.join(PurePosixPath(link).parent.as_posix(), target))
        if os.path.isabs(target) or resolved == ".." or resolved.startswith("../"):
            raise DiscoveryError(f"the symlink {link} points outside the repo: {target}")
        return PurePosixPath(resolved).as_posix()
