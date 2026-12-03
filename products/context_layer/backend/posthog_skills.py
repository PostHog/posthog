import re
from functools import cache
from pathlib import Path

import yaml

from posthog.dataclasses import frozen

_PRODUCTS_DIR = Path(__file__).resolve().parents[2]
_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_WORD = re.compile(r"[^\W_]+")
MAX_SKILL_START_CHARS = 1_500
MAX_MATCH_LINES = 2
MAX_MATCH_LINE_CHARS = 240


@frozen
class PostHogSkill:
    name: str
    description: str
    body: str

    def matches(self, query: str) -> list[str]:
        words = {word for word in _WORD.findall(query.lower()) if len(word) >= 4}
        lines: list[str] = []
        for line in self.body.splitlines():
            lowered = line.lower()
            if line.strip() and sum(word in lowered for word in words) >= 2:
                lines.append(line.strip()[:MAX_MATCH_LINE_CHARS])
                if len(lines) == MAX_MATCH_LINES:
                    break
        return lines


@cache
def posthog_skills() -> tuple[PostHogSkill, ...]:
    """A skill behind a `feature_flag` or limited to some `consumers` is left out, because `learn` refuses it to
    some of the callers it would be suggested to."""
    skills: dict[str, PostHogSkill] = {}
    for path in _PRODUCTS_DIR.glob("*/skills/*/SKILL.md"):
        text = path.read_text(encoding="utf-8")
        match = _FRONTMATTER.match(text)
        if match is None:
            continue
        header = yaml.safe_load(match.group(1))
        metadata = header.get("metadata") or {}
        name = header["name"]
        if metadata.get("audience") != "customer" or metadata.get("feature_flag") or metadata.get("consumers"):
            continue
        description = " ".join(str(header.get("description", "")).split())
        skills[name] = PostHogSkill(name=name, description=description, body=text[match.end() :])
    return tuple(skills[name] for name in sorted(skills))
