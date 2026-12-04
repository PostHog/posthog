"""R1: the path groups of the workflow's paths-filter step."""

import re
from dataclasses import dataclass

from postmono_posthog.workflow import DiscoveryError, WorkflowText, indent_of, is_content, nested_lines

BRACES = re.compile(r"\{([^{}]*)\}")
# Picomatch forms that GlobSet cannot read the same way: extglobs and a YAML anchor or alias.
REFUSED_STARTS = ("&", "*(", "?(", "+(", "@(", "!(")


@dataclass(frozen=True)
class FilterGroup:
    """One paths-filter group. Any exclude vetoes any include, whatever their order."""

    name: str
    includes: tuple[str, ...]
    excludes: tuple[str, ...]

    def as_globset(self) -> list[str]:
        """The group as GlobSet patterns. GlobSet lets the last match decide, so the excludes go last to keep their
        veto over every include."""
        return [*self.includes, *(f"!{pattern}" for pattern in self.excludes)]


class PathsFilterReader:
    """Reads the named groups of the `filters` block of the step with `id: <step>` in one job.

    Only the named groups are parsed. Inside them a line is a comment, the group key, or `- <glob>` (quoted or bare)
    with an optional trailing comment. Anything else is refused: a status prefix, an extglob, an anchor or alias, or
    unbalanced braces would each be read differently than the paths-filter action reads it.
    """

    def __init__(self, workflow: WorkflowText, job: str, step: str) -> None:
        self.workflow = workflow
        self.job = job
        self.step = step

    def groups(self, names: list[str]) -> dict[str, FilterGroup]:
        block = self._filters_block()
        found: dict[str, FilterGroup] = {}
        keys = [index for index, line in enumerate(block) if is_content(line)]
        if not keys:
            raise DiscoveryError(f"the {self.step} step's filters block is empty")
        group_indent = indent_of(block[keys[0]])
        for index in keys:
            line = block[index]
            if indent_of(line) != group_indent:
                continue
            name = line.split("#")[0].strip().removesuffix(":")
            if name not in names:
                continue
            if name in found:
                raise DiscoveryError(f"the filters block defines {name!r} twice")
            found[name] = self._group(name, nested_lines(block, index))
        missing = [name for name in names if name not in found]
        if missing:
            raise DiscoveryError(f"the {self.step} step's filters block has no group {', '.join(missing)}")
        return found

    def _filters_block(self) -> list[str]:
        lines = self.workflow.job(self.job)
        ids = [index for index, line in enumerate(lines) if line.split("#")[0].strip() == f"id: {self.step}"]
        if len(ids) != 1:
            raise DiscoveryError(f"job {self.job!r} has {len(ids)} steps with id {self.step!r}, not one")
        step_lines = nested_lines(lines, self._step_start(lines, ids[0]))
        starts = [index for index, line in enumerate(step_lines) if line.split("#")[0].strip() == "filters: |"]
        if len(starts) != 1:
            raise DiscoveryError(f"step {self.step!r} has {len(starts)} `filters: |` blocks, not one")
        return nested_lines(step_lines, starts[0])

    def _step_start(self, lines: list[str], id_line: int) -> int:
        """The `- ` line that opens the step holding `id_line`, two columns left of the step's keys."""
        item_indent = indent_of(lines[id_line]) - 2
        for index in range(id_line, -1, -1):
            line = lines[index]
            if indent_of(line) == item_indent and line.strip().startswith("- "):
                return index
        raise DiscoveryError(f"the step with id {self.step!r} opens no list item")

    def _group(self, name: str, lines: list[str]) -> FilterGroup:
        includes: list[str] = []
        excludes: list[str] = []
        for line in lines:
            if not is_content(line):
                continue
            for pattern in self._expand(self._pattern(name, line.strip())):
                if pattern.startswith("!"):
                    excludes.append(pattern[1:])
                else:
                    includes.append(pattern)
        if not includes:
            raise DiscoveryError(f"filter group {name!r} names no path")
        return FilterGroup(name=name, includes=tuple(includes), excludes=tuple(excludes))

    def _pattern(self, group: str, item: str) -> str:
        if not item.startswith("- "):
            raise DiscoveryError(f"filter group {group!r} has a line that is no list item: {item!r}")
        value = item[2:].strip()
        if value[:1] in ("'", '"'):
            end = value.find(value[0], 1)
            if end == -1:
                raise DiscoveryError(f"filter group {group!r} has an unclosed quote: {item!r}")
            rest = value[end + 1 :].strip()
            if rest and not rest.startswith("#"):
                raise DiscoveryError(f"filter group {group!r} has text after a quoted glob: {item!r}")
            pattern = value[1:end]
        else:
            pattern = value.split(" #")[0].strip()
        if not pattern or ": " in pattern or pattern.endswith(":"):
            raise DiscoveryError(f"filter group {group!r} has a status prefix or an empty glob: {item!r}")
        if pattern.startswith(REFUSED_STARTS) or any(f"{mark}(" in pattern for mark in "*?+@!"):
            raise DiscoveryError(f"filter group {group!r} has an extglob, anchor or alias: {item!r}")
        if pattern.startswith("!") and pattern.count("!") > 1:
            raise DiscoveryError(f"filter group {group!r} has a negation inside a glob: {item!r}")
        return pattern

    def _expand(self, pattern: str) -> list[str]:
        """Expands `{a,b}` into one glob per alternative, innermost braces first. Picomatch reads braces the same way,
        so no author has to avoid them."""
        match = BRACES.search(pattern)
        if match is None:
            if "{" in pattern or "}" in pattern:
                raise DiscoveryError(f"filter glob {pattern!r} has unbalanced braces")
            return [pattern]
        expanded: list[str] = []
        for alternative in match.group(1).split(","):
            expanded.extend(self._expand(pattern[: match.start()] + alternative + pattern[match.end() :]))
        return expanded
