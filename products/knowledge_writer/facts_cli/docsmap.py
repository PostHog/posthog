"""Docsmap JSON and lazy outline section-reference loading/saving."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from .schema import (
    BindBatchOutput as BindBatchOutput,
    BindDraftInput as BindDraftInput,
    BindInput as BindInput,
    BindOutput as BindOutput,
    Claim,
    FactsRegister,
)

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


@dataclass(frozen=True, kw_only=True, slots=True)
class CompletenessReport:
    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def source_to_page_url(source_or_url: str) -> str:
    raise NotImplementedError


def page_url_to_source(page_url: str) -> str:
    raise NotImplementedError


def _extract_chapter_refs(ch_doc: object, ref_map: dict[str, str]) -> None:
    raise NotImplementedError


def load_outline_ref_map(facts_root: Path, product: str) -> dict[str, str]:
    raise NotImplementedError


def _docsmap_has_section_refs(pages: list[object]) -> bool:
    raise NotImplementedError


def resolve_piece_fact_codes(facts_raw: object, outline_refs: Mapping[str, str]) -> tuple[str, ...]:
    raise NotImplementedError


def _claim_from_piece(
    piece: dict[str, object], *, source_path: str, page_url: str, outline_refs: Mapping[str, str]
) -> Claim | None:
    raise NotImplementedError


def _load_page_claims(
    page_obj: Mapping[str, object], outline_refs: Mapping[str, str], claims: dict[str, Claim], aliases: dict[str, str]
) -> None:
    raise NotImplementedError


class LoadedDocsmapClaims(NamedTuple):
    claims: dict[str, Claim]
    aliases: dict[str, str]
    raw_docsmap: dict[str, object]
    outline_refs: dict[str, str]


class NormalizedBindPage(NamedTuple):
    page_url: str
    source_path: str


def load_claims_from_docsmap(facts_root: Path, product: str, docsmap_path: Path) -> LoadedDocsmapClaims:
    raise NotImplementedError


def resolve_claim_id(register: FactsRegister, claim_id_or_piece_id: str) -> str | None:
    raise NotImplementedError


def _serialize_claim_facts(
    claim: Claim, base_piece: Mapping[str, object] | None, outline_refs: Mapping[str, str]
) -> list[str]:
    raise NotImplementedError


def _resolve_piece_identity(
    claim: Claim, base_piece: Mapping[str, object] | None, piece_seq: int
) -> tuple[str, list[str]]:
    raise NotImplementedError


def _build_piece_dict(
    claim: Claim, base_piece: Mapping[str, object] | None, piece_seq: int, outline_refs: Mapping[str, str]
) -> dict[str, object]:
    raise NotImplementedError


def _recompute_docsmap_totals(pages: list[dict[str, object]]) -> dict[str, int]:
    raise NotImplementedError


def _rebuild_existing_page(
    page_obj: dict[str, object], remaining_claims: dict[str, Claim], outline_refs: Mapping[str, str]
) -> dict[str, object]:
    raise NotImplementedError


def save_docsmap_json(facts_root: Path, register: FactsRegister) -> None:
    raise NotImplementedError


def normalize_bind_page(register: FactsRegister, raw_page: str) -> NormalizedBindPage:
    raise NotImplementedError


def validate_register_completeness(register: FactsRegister, *, docs_dir: Path | None = None) -> CompletenessReport:
    raise NotImplementedError
