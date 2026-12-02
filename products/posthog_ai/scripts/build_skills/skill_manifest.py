"""The manifest models that describe a built skill bundle."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field, model_validator

from . import frontmatter, reserved_names

MANIFEST_VERSION = "1.0.0"


class DiscoveredSkill(BaseModel):
    name: str
    source_file: Path
    product_dir: Path
    depth: int


class SkillFile(BaseModel):
    path: str
    content: str


class SkillResource(BaseModel):
    name: str = Field(pattern=frontmatter.SKILL_NAME_PATTERN)
    description: str
    files: list[SkillFile]
    source: str
    aliases: list[str] = Field(default_factory=list)


def alias_collisions(skills: list[tuple[str, list[str], str]], reserved: frozenset[str] = frozenset()) -> list[str]:
    """One error for each alias that is already a skill's name, a reserved name, or another skill's alias.

    `skills` holds each skill's name, aliases and source. Consumers resolve an alias to one skill, so a
    collision would serve a different skill than its author meant.
    """
    names = {name: source for name, _aliases, source in skills}
    claimed: dict[str, str] = {}
    errors: list[str] = []
    for _name, aliases, source in skills:
        for alias in aliases:
            if alias in names:
                errors.append(f"Alias '{alias}' in {source} is already the name of the skill in {names[alias]}")
            elif alias in reserved:
                errors.append(f"Alias '{alias}' in {source} is a skill name that PostHog/context-mill owns")
            elif alias in claimed:
                errors.append(f"Alias '{alias}' in {source} is already an alias of the skill in {claimed[alias]}")
            else:
                claimed[alias] = source
    return errors


class SkillManifest(BaseModel):
    version: str = MANIFEST_VERSION
    resources: list[SkillResource] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reject_duplicate_names(self) -> SkillManifest:
        """Every resource writes to ``dist/skills/<name>``, so two resources sharing a
        name merge into one directory and the later entry point overwrites the earlier
        one. The lint deduplicates the source names, which the rendered frontmatter name
        can differ from, so the collision is only visible here.
        """
        seen: dict[str, str] = {}
        for resource in self.resources:
            if resource.name in seen:
                raise ValueError(f"Duplicate skill name '{resource.name}': {seen[resource.name]} and {resource.source}")
            seen[resource.name] = resource.source
        # Consumers resolve a context-mill skill's own name before any alias, so an alias of one would never resolve.
        errors = alias_collisions(
            [(resource.name, resource.aliases, resource.source) for resource in self.resources],
            reserved=reserved_names.OMNIBUS_SKILL_NAMES,
        )
        if errors:
            raise ValueError("; ".join(errors))
        return self
