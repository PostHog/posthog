"""Checks for the names and paths the replay tools read from case files and command lines and then write under a
scratch or output directory. A name or path that fails them could write outside that directory."""


def is_plain_name(name: object) -> bool:
    """Whether `name` names one entry of a directory, so joining it to that directory cannot leave it."""
    return isinstance(name, str) and name not in ("", ".", "..") and not any(char in name for char in "/\\\0")


def is_repo_path(path: object) -> bool:
    """Whether `path` is spelled the way git spells a repo path: relative, with no empty, `.` or `..` segment, so it
    stays inside the repo it is joined to."""
    return isinstance(path, str) and "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))
