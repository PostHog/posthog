"""Checks for the names and paths the replay tools read from case files and command lines and then write under a
scratch or output directory. A name or path that fails them could write outside that directory."""

from pathlib import PureWindowsPath


def is_plain_name(name: object) -> bool:
    """Whether `name` names one entry of a directory, so joining it to that directory cannot leave it."""
    return isinstance(name, str) and name not in ("", ".", "..") and not any(char in name for char in "/\\\0")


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
