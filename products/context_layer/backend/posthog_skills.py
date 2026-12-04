import re
from functools import cache
from pathlib import Path

import yaml

from posthog.dataclasses import frozen

_PRODUCTS_DIR = Path(__file__).resolve().parents[2]
_FRONTMATTER = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
MAX_SKILL_START_CHARS = 1_500


@frozen
class PostHogSkill:
    name: str
    description: str
    body: str
    feature_flag: str | None = None
    consumers: tuple[str, ...] = ()


@cache
def posthog_skills() -> tuple[PostHogSkill, ...]:
    """Every skill `learn` serves to customers. `feature_flag` and `consumers` say which callers get a skill."""
    skills: dict[str, PostHogSkill] = {}
    for path in _PRODUCTS_DIR.glob("*/skills/*/SKILL.md"):
        text = path.read_text(encoding="utf-8")
        match = _FRONTMATTER.match(text)
        if match is None:
            continue
        header = yaml.safe_load(match.group(1))
        metadata = header.get("metadata") or {}
        name = header["name"]
        if metadata.get("audience") != "customer":
            continue
        skills[name] = PostHogSkill(
            name=name,
            description=" ".join(str(header.get("description", "")).split()),
            body=text[match.end() :],
            # Any value is a flag key, as it is for `learn`, so a malformed one serves the skill to nobody.
            feature_flag=None if metadata.get("feature_flag") is None else str(metadata["feature_flag"]),
            consumers=tuple(c.strip() for c in str(metadata.get("consumers", "")).split(",") if c.strip()),
        )
    return tuple(skills[name] for name in sorted(skills))
