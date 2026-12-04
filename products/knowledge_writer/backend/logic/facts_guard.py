"""Server-side validation and monotonic code guard for untrusted `facts-change.json` artifacts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

import yaml

from ...facts_cli.schema import CODE_RE as CODE_RE

FACTS_CHANGE_ARTIFACT_NAME = "facts-change.json"
MAX_FACTS_CHANGE_BYTES = 25 * 1024 * 1024
MAX_FACTS_FILE_BYTES = 8 * 1024 * 1024
MAX_FACTS_CHANGED_FILES = 32
MAX_PATH_BYTES = 255
DIRECTORY_MODE = 16384
PROTECTED_FACTS_ROOT_FILES = frozenset({"repos.yml", "public-tools.yml"})
VALID_BRANCH_OUTCOMES = frozenset({"pin_bump", "facts_only", "facts_and_docs"})


class TreeEntryLike(Protocol):
    @property
    def mode(self) -> int: ...

    @property
    def oid(self) -> str: ...


class TreeLike(Protocol):
    @property
    def entries(self) -> Mapping[str, TreeEntryLike | None]: ...

    @property
    def texts(self) -> Mapping[str, str | None]: ...


class FactsChangeRefused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsVerifiedQuote:
    code: str
    repo: str
    path: str
    quote: str


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsChangeSummary:
    bumped_pins: int = 0
    updated_facts: tuple[str, ...] = ()
    retired_facts: tuple[str, ...] = ()
    minted_facts: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True, slots=True)
class FactsChangeManifest:
    version: int
    product: str
    base_sha: str
    source_repository: str | None
    source_commit_sha: str | None
    branch_outcome: str
    summary: FactsChangeSummary
    verified_quotes: tuple[FactsVerifiedQuote, ...]
    written: Mapping[str, bytes]
    deleted: frozenset[str]
    patches: Mapping[str, str]
    run_id: str | None = None
    has_staged_mutations: bool = False

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(self.written) | self.deleted


def _is_unsafe_path(path: str) -> bool:
    raise NotImplementedError


def _has_colliding_paths(paths: list[str]) -> bool:
    raise NotImplementedError


def protected_facts_paths(product: str) -> frozenset[str]:
    raise NotImplementedError


def _is_allowed_product_path(path: str, product: str) -> bool:
    raise NotImplementedError


class _UniqueKeySafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    raise NotImplementedError


_UniqueKeySafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _strict_yaml_load(text: str) -> object:
    raise NotImplementedError


def facts_change_artifact(artifacts: list) -> dict | None:
    raise NotImplementedError


def _decode_b64_file(raw_b64: object) -> bytes:
    raise NotImplementedError


def _parse_summary(raw_summary: object) -> FactsChangeSummary:
    raise NotImplementedError


def _parse_quotes(raw_quotes: object) -> tuple[FactsVerifiedQuote, ...]:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _ParsedManifestFiles:
    written: dict[str, bytes]
    deleted: frozenset[str]
    patches: dict[str, str]


def _parse_manifest_files(files_raw: list[object]) -> _ParsedManifestFiles:
    raise NotImplementedError


def parse_facts_change(raw: bytes) -> FactsChangeManifest:
    raise NotImplementedError


def _is_absent_or_dir(entry: TreeEntryLike | None) -> bool:
    raise NotImplementedError


def _validate_repos_yml(text: str) -> None:
    raise NotImplementedError


def _validate_jsonl_shard(expected_product: str, text: str) -> None:
    raise NotImplementedError


def _parse_json_dict(text: str) -> dict[object, object]:
    raise NotImplementedError


def _validate_single_file_schema(expected_product: str, path: str, text: str) -> None:
    raise NotImplementedError


def _validate_file_schemas(expected_product: str, head_by_path: Mapping[str, str]) -> None:
    raise NotImplementedError


def _extract_codes_sets(codes_dict: Mapping[object, object]) -> tuple[set[str], dict[str, dict[object, object]]]:
    raise NotImplementedError


def _code_namespace_and_num(code: str, expected_prefix: str) -> tuple[str, int]:
    raise NotImplementedError


def _verify_tombstones_and_drops(
    base_live: set[str],
    base_retired: Mapping[str, Mapping[object, object]],
    head_live: set[str],
    head_retired: Mapping[str, Mapping[object, object]],
) -> None:
    raise NotImplementedError


def _guard_codes_invariants(base_codes_text: str | None, head_codes_text: str | None, product_prefix: str) -> set[str]:
    raise NotImplementedError


def _outline_refs_from_chapter(raw_text: str, head_live: set[str]) -> set[str]:
    raise NotImplementedError


def _collect_valid_outline_refs(
    expected_product: str, tree_texts: Mapping[str, str | None], head_by_path: Mapping[str, str], head_live: set[str]
) -> set[str]:
    raise NotImplementedError


def _guard_piece_refs(piece: Mapping[object, object], valid_fact_refs: set[str], seam_codes: frozenset[str]) -> None:
    raise NotImplementedError


def _guard_referential_integrity(
    docsmap_text: str | None, valid_fact_refs: set[str], seam_codes: frozenset[str]
) -> None:
    raise NotImplementedError


def _check_manifest_boundaries(
    manifest: FactsChangeManifest, *, expected_product: str, tree: TreeLike, has_writer_change: bool
) -> None:
    raise NotImplementedError


def _build_changed_files(manifest: FactsChangeManifest, tree: TreeLike, head_by_path: Mapping[str, str]) -> list[dict]:
    raise NotImplementedError


def guard_facts_change(
    manifest: FactsChangeManifest,
    *,
    expected_product: str,
    product_prefix: str,
    tree: TreeLike,
    seam_codes: frozenset[str] = frozenset(),
    has_writer_change: bool = False,
) -> list[dict]:
    raise NotImplementedError
