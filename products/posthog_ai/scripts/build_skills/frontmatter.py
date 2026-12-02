"""Parsing and validating the YAML frontmatter of a skill entry point."""

from __future__ import annotations

import re

import yaml
from pydantic import BaseModel, Field, PrivateAttr, ValidationError, model_validator

_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)

_MAX_SKILL_DESCRIPTION_LENGTH = 1024

# A skill name becomes a directory under dist/skills and .agents/skills, so it must stay one path segment.
SKILL_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]*$"

# Runtimes read these through `skill-get`, but the published bundle ships them to every agent's skill listing.
# Mirrors the prefixes in `products/signals/backend/scout_harness/skill_loader.py` and `products/review_hog/backend/reviewer/skill_loader.py`.
RUNTIME_SKILL_PREFIXES = (
    "signals-scout-",
    "review-hog-perspective-",
    "review-hog-blind-spots-",
    "review-hog-validation-",
    "review-hog-resolution-",
)


# Stricter than SKILL_NAME_PATTERN: it matches `SKILL_NAME` in services/mcp/src/skills/skill-catalog.ts, and the
# MCP server and hog silently drop an alias outside it, so the build must refuse one instead of publishing it.
_ALIAS_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def comma_list(value: str) -> list[str]:
    """The Agent Skills spec makes metadata values strings, so a list in one, such as `consumers`, is comma-separated."""
    return [item.strip() for item in value.split(",") if item.strip()]


def parse_aliases(value: object, name: str) -> list[str]:
    """Read `metadata.aliases`: other names consumers resolve to this skill, such as its name before a rename."""
    if value is None:
        return []
    if not isinstance(value, str):
        raise ValueError("`metadata.aliases` must be skill names separated by commas")
    aliases = comma_list(value)
    for alias in aliases:
        if not _ALIAS_NAME_RE.match(alias):
            raise ValueError(f"alias '{alias}' is not a valid skill name")
        if alias == name:
            raise ValueError(f"alias '{alias}' is the skill's own name")
    if len(set(aliases)) != len(aliases):
        raise ValueError("`metadata.aliases` lists a name twice")
    return aliases


class SkillFrontmatter(BaseModel):
    name: str = Field(pattern=SKILL_NAME_PATTERN)
    description: str = Field(max_length=_MAX_SKILL_DESCRIPTION_LENGTH)
    disable_model_invocation: bool = Field(default=False, alias="disable-model-invocation")
    metadata: dict[str, object] | None = None
    _aliases: list[str] = PrivateAttr(default_factory=list)

    @property
    def aliases(self) -> list[str]:
        return self._aliases

    @model_validator(mode="after")
    def _aliases_are_skill_names(self) -> SkillFrontmatter:
        self._aliases = parse_aliases((self.metadata or {}).get("aliases"), self.name)
        return self

    @model_validator(mode="after")
    def _runtime_skills_stay_out_of_the_listing(self) -> SkillFrontmatter:
        if self.name.startswith(RUNTIME_SKILL_PREFIXES) and not self.disable_model_invocation:
            raise ValueError(
                f"'{self.name}' is a runtime-internal skill, so it must set "
                "`disable-model-invocation: true` to keep its description out of users' skill listings"
            )
        return self


def validate_frontmatter(text: str, source_label: str = "<unknown>") -> SkillFrontmatter:
    """Parse and validate frontmatter from rendered skill text.

    Raises ``ValueError`` if frontmatter is missing or invalid.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        raise ValueError(f"Missing YAML frontmatter in {source_label}")
    raw_yaml = match.group(1)
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML frontmatter in {source_label}: {e}") from e
    if not isinstance(parsed, dict):
        raise ValueError(f"Frontmatter must be a YAML mapping in {source_label}")
    try:
        return SkillFrontmatter.model_validate(parsed)
    except ValidationError as e:
        raise ValueError(f"Invalid frontmatter in {source_label}: {e}") from e


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Extract YAML frontmatter and body from a skill file.

    Returns (metadata_dict, body_without_frontmatter).
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw_yaml = match.group(1)
    body = text[match.end() :]
    parsed = yaml.safe_load(raw_yaml)
    if not isinstance(parsed, dict):
        return {}, text

    metadata: dict[str, str] = {str(k): str(v) for k, v in parsed.items()}
    return metadata, body
