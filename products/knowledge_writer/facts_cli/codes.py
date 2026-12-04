"""Register metadata, `CSafeLoader` YAML I/O, monotonic code minting, and retirement."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from .docsmap import (
    CompletenessReport as CompletenessReport,
    validate_register_completeness as validate_register_completeness,
)
from .schema import FactsRegister, ProductScopeConfig, RetiredTombstone, SettledRunRecord

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def yaml_load(text: str) -> object:
    raise NotImplementedError


def yaml_dump(data: object, *, allow_unicode: bool = False) -> str:
    raise NotImplementedError


def resolve_facts_root(facts_dir: Path) -> Path:
    raise NotImplementedError


def normalize_repo_key(repo: str, existing_repos: Mapping[str, str] | None = None) -> str:
    raise NotImplementedError


def _default_repo_slug(repo_key: str) -> str:
    raise NotImplementedError


class ParsedFactCode(NamedTuple):
    prefix: str
    surface: str
    kind: str
    number: int


def parse_fact_code(code: str) -> ParsedFactCode:
    raise NotImplementedError


def _extract_excluded_globs(loaded: Mapping[str, object]) -> tuple[str, ...]:
    raise NotImplementedError


def _extract_docs_roots(loaded: Mapping[str, object]) -> tuple[str, ...]:
    raise NotImplementedError


def load_scope_config(facts_root: Path, product: str) -> tuple[ProductScopeConfig | None, int | None]:
    raise NotImplementedError


def _parse_retired_entry(entry: dict[str, object]) -> RetiredTombstone:
    raise NotImplementedError


def _load_retired_map(codes_data: Mapping[str, object]) -> dict[str, RetiredTombstone]:
    raise NotImplementedError


def _load_settled_runs(codes_data: Mapping[str, object]) -> dict[str, SettledRunRecord]:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _LoadedRepos:
    repos: dict[str, str]
    repo_slugs: dict[str, str]
    primary_repo: str | None


def _load_repos_yml(facts_root: Path) -> _LoadedRepos:
    raise NotImplementedError


def _infer_code_width(explicit_width: int | None, all_codes: list[str]) -> int:
    raise NotImplementedError


def _infer_prefix(
    codes_dict: Mapping[str, object], scope_cfg: ProductScopeConfig | None, all_codes: list[str], product: str
) -> str:
    raise NotImplementedError


def _overlay_fact_states(register: FactsRegister, parsed: Mapping[str, object]) -> None:
    raise NotImplementedError


def _overlay_claim_states(register: FactsRegister, parsed: Mapping[str, object]) -> None:
    raise NotImplementedError


def apply_triaged_overlay(register: FactsRegister, triaged_json: str | None) -> None:
    raise NotImplementedError


def load_register(
    facts_dir: Path,
    product: str,
    *,
    include_codes: bool = True,
    include_claims: bool = True,
    include_seams: bool = False,
    triaged_state_json: str | None = None,
) -> FactsRegister:
    raise NotImplementedError


def _save_repos_yml(facts_root: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def _serialize_retired_tombstones(retired: Mapping[str, RetiredTombstone]) -> list[dict[str, object]]:
    raise NotImplementedError


@dataclass(frozen=True, kw_only=True, slots=True)
class _MergedCodesLeaves:
    leaves: dict[str, object]
    leaf_titles: dict[str, object]


def _merge_codes_leaves(codes_out: Mapping[str, object], register: FactsRegister) -> _MergedCodesLeaves:
    raise NotImplementedError


def _save_codes_yml(facts_root: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def save_register(facts_dir: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def mint_fact_code(register: FactsRegister, surface: str, *, kind: str = "F", width: int | None = None) -> str:
    raise NotImplementedError


def mint_claim_id(register: FactsRegister) -> str:
    raise NotImplementedError


def retire_fact_code(
    register: FactsRegister,
    code: str,
    *,
    reason: str,
    retired_at: str,
    replaced_by: str | None = None,
    run_id: str | None = None,
) -> tuple[RetiredTombstone, tuple[str, ...]]:
    raise NotImplementedError
