from collections.abc import Callable
from functools import cache
from pathlib import PurePosixPath

WILDCARDS = ("*", "?", "[")


class GlobSet:
    """Repo-relative path globs. `**` spans directories, and the last pattern that matches a path decides, as in
    .gitignore: a `!` pattern removes what earlier ones matched, and a later plain pattern adds it back."""

    def __init__(self, patterns: list[str] | tuple[str, ...]) -> None:
        self.patterns = tuple(patterns)
        self.include = tuple(pattern for pattern in self.patterns if not pattern.startswith("!"))

    def match(self, path: str) -> bool:
        candidate = PurePosixPath(path)
        matched = False
        for pattern in self.patterns:
            if pattern.startswith("!"):
                if candidate.full_match(pattern[1:]):
                    matched = False
            elif candidate.full_match(pattern):
                matched = True
        return matched

    def __bool__(self) -> bool:
        return bool(self.include)


def is_literal(pattern: str) -> bool:
    return not any(wildcard in pattern for wildcard in WILDCARDS)


class GlobOverlap:
    """Whether one path can match two globs.

    A `[...]` class counts as any one character, so the answer can be yes when no path fits both, never no when
    one does. That keeps `postmono check` from refusing a glob that some admitted path matches.
    """

    def __init__(self, left: str, right: str) -> None:
        self.left = left
        self.right = right

    def exists(self) -> bool:
        return self._walk(self.left.split("/"), self.right.split("/"), "**", self._names_overlap)

    def _names_overlap(self, left: str, right: str) -> bool:
        return self._walk(self._tokens(left), self._tokens(right), "*", self._characters_overlap)

    def _characters_overlap(self, left: str, right: str) -> bool:
        return left == right or "?" in (left, right)

    def _tokens(self, name: str) -> list[str]:
        tokens: list[str] = []
        index = 0
        while index < len(name):
            end = name.find("]", index + 1) if name[index] == "[" else -1
            if end != -1:
                tokens.append("?")
                index = end + 1
                continue
            tokens.append(name[index])
            index += 1
        return tokens

    def _walk(self, left: list[str], right: list[str], star: str, overlap: Callable[[str, str], bool]) -> bool:
        """Matches two token lists where `star` stands for any run of tokens, like two wildcard patterns."""

        @cache
        def step(i: int, j: int) -> bool:
            if i == len(left) and j == len(right):
                return True
            if i < len(left) and left[i] == star:
                return step(i + 1, j) or (j < len(right) and step(i, j + 1))
            if j < len(right) and right[j] == star:
                return step(i, j + 1) or (i < len(left) and step(i + 1, j))
            if i == len(left) or j == len(right):
                return False
            return overlap(left[i], right[j]) and step(i + 1, j + 1)

        return step(0, 0)
