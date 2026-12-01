from pathlib import PurePosixPath


class GlobSet:
    """Repo-relative path globs. `**` spans directories, and a `!` pattern removes what earlier ones matched."""

    def __init__(self, patterns: list[str] | tuple[str, ...]) -> None:
        self.patterns = tuple(patterns)
        self.include = tuple(pattern for pattern in self.patterns if not pattern.startswith("!"))
        self.exclude = tuple(pattern[1:] for pattern in self.patterns if pattern.startswith("!"))

    def match(self, path: str) -> bool:
        candidate = PurePosixPath(path)
        if not any(candidate.full_match(pattern) for pattern in self.include):
            return False
        return not any(candidate.full_match(pattern) for pattern in self.exclude)

    def __bool__(self) -> bool:
        return bool(self.include)
