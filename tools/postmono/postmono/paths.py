def is_plain_name(name: str) -> bool:
    """Whether `name` names one entry of a directory, so joining it to that directory cannot leave it."""
    return name not in ("", ".", "..") and not any(char in name for char in "/\\\0")


def is_repo_path(path: str) -> bool:
    """Whether `path` is spelled the way git spells a repo path: relative, with no empty, `.` or `..` segment.

    Such a path stays inside the repo. Paths are matched as strings, so any other spelling of a path inside the repo
    would match nothing.
    """
    return "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))
