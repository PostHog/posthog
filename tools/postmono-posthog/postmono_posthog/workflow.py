"""Restricted reads of a GitHub Actions workflow file, with the standard library only.

The adapter runs before any environment sync, so it has no YAML parser. Each reader finds one marked block by its
indentation and refuses what it does not understand, so a workflow edit can never make a reader return less.
"""

from pathlib import Path


class DiscoveryError(Exception):
    """A source the model cannot be built from. `model` writes no file, and CI runs its full fallback."""


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def is_content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def nested_lines(lines: list[str], start: int) -> list[str]:
    """The lines nested under `lines[start]`: every following line until a content line indented no deeper."""
    base = indent_of(lines[start])
    block: list[str] = []
    for line in lines[start + 1 :]:
        if is_content(line) and indent_of(line) <= base:
            break
        block.append(line)
    return block


class WorkflowText:
    def __init__(self, path: Path) -> None:
        try:
            self.lines = path.read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeDecodeError) as error:
            raise DiscoveryError(f"cannot read {path}: {error}") from error
        self.path = path

    def job(self, name: str) -> list[str]:
        """The lines of the job `name` under the top-level `jobs:` key, its key line first."""
        if "jobs:" not in self.lines:
            raise DiscoveryError(f"{self.path} has no top-level jobs")
        jobs_at = self.lines.index("jobs:")
        children = [index for index in range(jobs_at + 1, len(self.lines)) if is_content(self.lines[index])]
        if not children:
            raise DiscoveryError(f"{self.path} has no jobs")
        job_indent = indent_of(self.lines[children[0]])
        found = [
            index
            for index in children
            if indent_of(self.lines[index]) == job_indent and self.lines[index].split("#")[0].strip() == f"{name}:"
        ]
        if len(found) != 1:
            raise DiscoveryError(f"{self.path} has {len(found)} jobs named {name!r}, not one")
        return [self.lines[found[0]], *nested_lines(self.lines, found[0])]
