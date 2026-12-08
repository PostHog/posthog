"""Treatment text for a scout experiment that varies a canonical scout's skill.

A variant lives in the repo next to the canonical skill it changes:

    products/signals/skills/<scout>/variants/<flag-key>/<variant>/
        SKILL.md        optional, replaces the body
        references/...  optional, replaces or adds files
        scripts/...

The canonical sync, `hogli build:skills` and `hogli lint:skills` read only `SKILL.md`,
`references/` and `scripts/` of a skill directory, so a variant never reaches a team's stored
skill row or its content hash. It reaches a run only through the per-run override in the skills
API (`scout_skill_variant_access.skill_variant_for_run`), and only for a run exposed to it.
"""

from __future__ import annotations

import json
import hashlib
from collections.abc import Mapping
from dataclasses import field
from functools import lru_cache
from pathlib import Path

from posthog.dataclasses import frozen

from products.signals.backend.scout_harness.lazy_seed import (
    _BYTECODE_CACHE_DIR,
    _FRONTMATTER_RE,
    _MAX_SKILL_BODY_BYTES,
    _MAX_SKILL_FILE_BYTES,
    _MAX_SKILL_FILE_COUNT,
    _MAX_SKILL_FILE_PATH_LENGTH,
    _SKILLS_DIR,
    CanonicalSkillParseError,
    _parse_canonical_skill,
)

VARIANTS_DIR_NAME = "variants"
VARIANT_SKILL_FILE = "SKILL.md"
_VARIANT_BUNDLE_SUBDIRS = ("references", "scripts")
# Matches `MCP_MAX_SKILL_BYTES` in the skills product, the most a served skill may hold in total.
_MAX_VARIANT_BYTES = 16 * 1024 * 1024


class SkillVariantError(ValueError):
    pass


@frozen
class SkillVariantFile:
    path: str
    content: str = field(repr=False)
    # Computed once when the variant loads, so a manifest read does not scan every file again.
    sha256: str
    size: int
    line_count: int
    char_count: int

    @classmethod
    def from_content(cls, *, path: str, content: str) -> SkillVariantFile:
        encoded = content.encode("utf-8")
        return cls(
            path=path,
            content=content,
            sha256=hashlib.sha256(encoded).hexdigest(),
            size=len(encoded),
            line_count=content.count("\n") + 1,
            char_count=len(content),
        )


@frozen
class SkillVariant:
    skill_name: str
    flag_key: str
    variant: str
    # None keeps the canonical body. Only the body of a variant `SKILL.md` is read, so a variant
    # cannot change the tools, pre-check, schema or role that the frontmatter sets.
    body: str | None = field(repr=False)
    # Each file replaces the canonical file at the same path, or adds a file the canonical skill
    # does not have.
    files: tuple[SkillVariantFile, ...] = field(repr=False)

    def file_content(self, path: str) -> str | None:
        return next((file.content for file in self.files if file.path == path), None)


@frozen
class SkillVariantKey:
    skill_name: str
    flag_key: str


def validate_skill_variant_dirs(
    declared: Mapping[SkillVariantKey, frozenset[str]], *, skills_dir: Path | None = None
) -> None:
    """Fail when the variant directories on disk and the declared treatment variants disagree.

    `declared` maps each skill body experiment to its non-control variants. Each one needs a
    directory that loads under the canonical sync's caps, and every directory under a scout's
    `variants/` must belong to a declared variant.
    """
    base = skills_dir or _SKILLS_DIR
    for key, variants in declared.items():
        for variant in sorted(variants):
            read_skill_variant(key.skill_name, key.flag_key, variant, skills_dir=base)

    if not base.is_dir():
        return
    for flag_dir in sorted(base.glob(f"*/{VARIANTS_DIR_NAME}/*")):
        key = SkillVariantKey(skill_name=flag_dir.parent.parent.name, flag_key=flag_dir.name)
        if not flag_dir.is_dir():
            raise SkillVariantError(f"Unexpected file in the variants directory of {key.skill_name}: {flag_dir}")
        if key not in declared:
            raise SkillVariantError(f"{flag_dir} has no skill body experiment for {key.skill_name} on this flag key")
        undeclared = sorted(entry.name for entry in flag_dir.iterdir() if entry.name not in declared[key])
        if undeclared:
            raise SkillVariantError(f"{flag_dir} holds undeclared variants: {', '.join(undeclared)}")


@lru_cache(maxsize=32)
def load_skill_variant(skill_name: str, flag_key: str, variant: str) -> SkillVariant:
    # Variant text ships with the deploy, so one read per process is enough.
    return read_skill_variant(skill_name, flag_key, variant)


def read_skill_variant(skill_name: str, flag_key: str, variant: str, *, skills_dir: Path | None = None) -> SkillVariant:
    skill_dir = (skills_dir or _SKILLS_DIR) / skill_name
    variant_dir = skill_dir / VARIANTS_DIR_NAME / flag_key / variant
    if not variant_dir.is_dir():
        raise SkillVariantError(f"Skill body experiment {flag_key} has no directory for {variant!r}: {variant_dir}")
    # A symlink would let a variant serve a file from outside the repository to a scout sandbox.
    symlinks = [path for path in (variant_dir, *variant_dir.rglob("*")) if path.is_symlink()]
    if symlinks:
        raise SkillVariantError(f"A variant may not hold symlinks: {symlinks[0]}")
    try:
        canonical = _parse_canonical_skill(skill_dir)
    except (CanonicalSkillParseError, OSError) as error:
        raise SkillVariantError(f"{skill_name} is not a canonical scout a variant can change: {error}") from error

    body: str | None = None
    files: list[SkillVariantFile] = []
    total_bytes = 0
    for file_path in sorted(variant_dir.rglob("*")):
        relative = file_path.relative_to(variant_dir)
        if not file_path.is_file() or _BYTECODE_CACHE_DIR in relative.parts:
            continue
        rel_path = relative.as_posix()
        try:
            content = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as error:
            raise SkillVariantError(f"Variant file is not UTF-8 text: {file_path}: {error}") from error
        total_bytes += len(content.encode("utf-8"))
        if total_bytes > _MAX_VARIANT_BYTES:
            raise SkillVariantError(f"Variant exceeds the {_MAX_VARIANT_BYTES} byte total limit: {variant_dir}")
        if rel_path == VARIANT_SKILL_FILE:
            match = _FRONTMATTER_RE.match(content)
            body = content[match.end() :] if match else content
            if len(body.encode("utf-8")) > _MAX_SKILL_BODY_BYTES:
                raise SkillVariantError(f"Variant body exceeds the {_MAX_SKILL_BODY_BYTES} byte limit: {file_path}")
            continue
        if len(relative.parts) < 2 or relative.parts[0] not in _VARIANT_BUNDLE_SUBDIRS:
            raise SkillVariantError(f"A variant may hold only SKILL.md, references/ and scripts/: {file_path}")
        if len(rel_path) > _MAX_SKILL_FILE_PATH_LENGTH:
            raise SkillVariantError(
                f"Variant file path '{rel_path}' exceeds the {_MAX_SKILL_FILE_PATH_LENGTH} char limit: {file_path}"
            )
        if len(content.encode("utf-8")) > _MAX_SKILL_FILE_BYTES:
            raise SkillVariantError(
                f"Variant file '{rel_path}' exceeds the {_MAX_SKILL_FILE_BYTES} byte limit: {file_path}"
            )
        files.append(SkillVariantFile.from_content(path=rel_path, content=content))

    if body is None and not files:
        raise SkillVariantError(f"Variant {variant!r} of {flag_key} changes nothing: {variant_dir}")
    served_paths = {file.path for file in canonical.files} | {file.path for file in files}
    if len(served_paths) > _MAX_SKILL_FILE_COUNT:
        raise SkillVariantError(
            f"Variant {variant!r} of {flag_key} serves {len(served_paths)} files, past the "
            f"{_MAX_SKILL_FILE_COUNT} file limit: {variant_dir}"
        )
    return SkillVariant(skill_name=skill_name, flag_key=flag_key, variant=variant, body=body, files=tuple(files))


def served_skill_sha256(*, body: str, files: Mapping[str, str], variant: SkillVariant | None) -> str:
    """A digest of the body and files a run reads, after the variant replaces what it changes.

    The run's `skill_version` names the stored row, not the text a treatment run read, and the
    variant text can change while an experiment runs. A readout compares runs on this digest.
    """
    served_files = dict(files)
    served_body = body
    if variant is not None:
        served_files.update((file.path, file.content) for file in variant.files)
        if variant.body is not None:
            served_body = variant.body
    payload = {"body": served_body, "files": sorted(served_files.items())}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()
