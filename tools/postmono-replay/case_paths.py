"""Checks for the names and paths the replay tools read from case files and command lines and then write under a
scratch or output directory, and the one way they write a file there. A name or path that fails the checks could
write outside that directory."""

import os
import tempfile
from pathlib import Path, PureWindowsPath


class UnsafeOutput(RuntimeError):
    pass


def is_plain_name(name: object) -> bool:
    """Whether `name` names one entry of a directory, so joining it to that directory cannot leave it.

    The tools run on POSIX only. A colon is refused too, because Windows reads `c:name` as a path on another drive and
    `name:stream` as a stream of `name`, so the name cannot leave the directory on Windows either.
    """
    return isinstance(name, str) and name not in ("", ".", "..") and not any(char in name for char in "/\\:\0")


def is_repo_path(path: object) -> bool:
    """Whether `path` is spelled the way git spells a repo path: relative, with no empty, `.` or `..` segment, so it
    stays inside the repo it is joined to.

    The tools join these paths with a native Path and run on POSIX, where the join reads them as git does. Windows reads
    a backslash as a separator and a leading `c:` as a drive, so a path that Windows would split differently is
    refused too. Then no platform can write it outside the directory it is joined to.
    """
    if not isinstance(path, str) or "\0" in path:
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    windows = PureWindowsPath(path)
    return not windows.drive and windows.parts == tuple(parts)


def replace_file(path: Path, text: str) -> None:
    """Writes `text` to a new file in the resolved directory of `path` and renames it over `path`.

    The output directories come from operator checkouts such as the corpus repo. Opening an existing entry there would
    follow a symlink and truncate the file it points to, which can be anywhere the operator can write. A rename
    replaces the directory entry itself and never follows it, and a symlink at `path` is refused so that it is not
    silently replaced either.
    """
    if path.is_symlink():
        raise UnsafeOutput(f"{path} is a symlink, so it is not written")
    directory = path.parent.resolve()
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(text)
        os.chmod(temporary, 0o644)
        os.replace(temporary, directory / path.name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
