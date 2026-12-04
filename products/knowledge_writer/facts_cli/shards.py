"""JSONL fact shard reading, hydration, targeted seam lookup, and atomic shard writes."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

import yaml

from .schema import Fact, FactsRegister, Pin, SeamFact

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
REGISTER_ROW_KEYS: tuple[str, ...] = (
    "product",
    "fact_idx",
    "fact_code",
    "leaf_key",
    "def_id",
    "repo",
    "path",
    "symbol",
    "surface",
    "section_key",
    "fact_type",
    "claim",
    "quote",
    "port_kind",
    "port_dir",
    "port_key",
    "feature_flags",
    "feature_flags_json",
    "lines",
    "pin",
    "pin_json",
)


def short_sha256(text: str, length: int = 12) -> str:
    raise NotImplementedError


def format_leaf_key(surface: str, pin: Pin, kind: str = "fact") -> str:
    raise NotImplementedError


class LinesRange(NamedTuple):
    start_line: int | None
    end_line: int | None


@dataclass(frozen=True, kw_only=True, slots=True)
class _PinMeta:
    commit: str
    md5: str
    start_line: int | None
    end_line: int | None


@dataclass(frozen=True, kw_only=True, slots=True)
class _FormattedPinFields:
    pin_str: str
    pin_json: str
    lines: str | None


def parse_lines_range(lines_val: object) -> LinesRange:
    raise NotImplementedError


def _pin_meta_from_json(pin_json_raw: str) -> _PinMeta:
    raise NotImplementedError


def parse_pin_row(row: Mapping[str, object]) -> Pin:
    raise NotImplementedError


def _extract_flag_from_row(row: Mapping[str, object]) -> str | None:
    raise NotImplementedError


def _opt_str(row: Mapping[str, object], key: str) -> str | None:
    raise NotImplementedError


def fact_from_rows(code: str, rows: list[dict[str, object]]) -> Fact:
    raise NotImplementedError


def _format_pin_fields(pin: Pin, prev_pin_json: object = None) -> _FormattedPinFields:
    raise NotImplementedError


def _resolve_own_runs(pin: Pin, prev_pin_json: object) -> list[list[int]]:
    raise NotImplementedError


def _attach_lifecycle_fields(row: dict[str, object], fact: Fact) -> dict[str, object]:
    raise NotImplementedError


def is_untouched_fact(fact: Fact) -> bool:
    raise NotImplementedError


def _update_single_pin_rows(product: str, fact: Fact) -> list[dict[str, object]]:
    raise NotImplementedError


def fact_to_rows(product: str, fact: Fact, *, start_idx: int = 0) -> list[dict[str, object]]:
    raise NotImplementedError


def read_jsonl_shard(shard_path: Path) -> list[dict[str, object]]:
    raise NotImplementedError


def load_product_rows(shards_dir: Path) -> tuple[list[dict[str, object]], dict[str, list[dict[str, object]]]]:
    raise NotImplementedError


def _prefix_from_tool_yml(tool_yml: Path) -> str | None:
    raise NotImplementedError


def _load_known_product_prefixes(facts_root: Path) -> dict[str, str]:
    raise NotImplementedError


def _peek_product_prefix(prod_dir: Path) -> str | None:
    raise NotImplementedError


def _read_product_seam_facts(prod_dir: Path) -> tuple[SeamFact, ...]:
    raise NotImplementedError


def load_seam_facts_for_codes(
    facts_root: Path, current_product: str, target_codes: Collection[str]
) -> dict[str, tuple[SeamFact, ...]]:
    raise NotImplementedError


def save_product_shards(shards_dir: Path, register: FactsRegister) -> None:
    raise NotImplementedError
