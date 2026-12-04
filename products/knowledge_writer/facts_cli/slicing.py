"""Source symbol slicing via Python `ast`, `yaml.compose` marks, and brace character scanning."""

from __future__ import annotations

import re
import ast
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NamedTuple

import yaml

from .schema import Pin, PinDeltaKind

YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
BRACE_DECL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "const",
        re.compile(
            "^\\s*(?:pub(?:\\([^)]*\\))?\\s+|export\\s+)?(?:const|static|let|val|var)\\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "function",
        re.compile(
            "^\\s*(?:pub(?:\\([^)]*\\))?\\s+|export\\s+|public\\s+|private\\s+|internal\\s+)?(?:async\\s+|suspend\\s+)?(?:fn|function|func|fun|def)\\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    (
        "class",
        re.compile(
            "^\\s*(?:pub(?:\\([^)]*\\))?\\s+|export\\s+|public\\s+|open\\s+|data\\s+|sealed\\s+)?(?:class|struct|enum|interface|type|object)\\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
)
_RUST_LIFETIME_RE = re.compile("^'[A-Za-z_][A-Za-z0-9_]*(?!')")


@dataclass(frozen=True, kw_only=True, slots=True)
class SymbolSlice:
    repo: str
    path: str
    symbol: str
    kind: str
    start_line: int
    end_line: int
    text: str
    md5: str


@dataclass(frozen=True, kw_only=True, slots=True)
class PinClassification:
    kind: PinDeltaKind
    pin: Pin
    updated_pin: Pin | None = None
    relocated_from: str | None = None


def compute_slice_md5(slice_text: str) -> str:
    raise NotImplementedError


def _expand_glob_variants(pattern: str) -> tuple[str, ...]:
    raise NotImplementedError


def _matches_glob(norm_path: str, pattern: str) -> bool:
    raise NotImplementedError


def is_excluded_source_path(repo: str, path: str, excluded_patterns: tuple[str, ...] = ()) -> bool:
    raise NotImplementedError


def _python_node_start(node: ast.AST) -> int:
    raise NotImplementedError


def _slice_from_lines(
    repo: str, path: str, symbol: str, kind: str, lines: list[str], start_line: int, end_line: int
) -> SymbolSlice:
    raise NotImplementedError


def _python_node_slices(repo: str, path: str, lines: list[str], node: ast.stmt) -> list[SymbolSlice]:
    raise NotImplementedError


def _index_python_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    raise NotImplementedError


def _scan_quoted(text: str, position: int, *, multiline: bool) -> int:
    raise NotImplementedError


def _is_rust_lifetime(text: str, position: int) -> bool:
    raise NotImplementedError


def _literal_end(text: str, position: int) -> int:
    raise NotImplementedError


_DEPTH_DELTAS: dict[str, tuple[int, int, int]] = {
    "{": (1, 0, 0),
    "}": (-1, 0, 0),
    "[": (0, 1, 0),
    "]": (0, -1, 0),
    "(": (0, 0, 1),
    ")": (0, 0, -1),
}


def _scan_statement_end(lines: list[str], start_idx: int) -> int:
    raise NotImplementedError


def _index_brace_or_line_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    raise NotImplementedError


class _LineSpan(NamedTuple):
    start_line: int
    end_line: int


def _yaml_node_span(lines: list[str], key_node: yaml.Node, val_node: yaml.Node) -> _LineSpan:
    raise NotImplementedError


def _index_yaml_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    raise NotImplementedError


def index_source_symbols(repo: str, path: str, text: str) -> tuple[SymbolSlice, ...]:
    raise NotImplementedError


def slice_symbol(repo: str, path: str, text: str, symbol: str) -> SymbolSlice | None:
    raise NotImplementedError


def classify_pin(
    pin: Pin,
    *,
    head_commit: str,
    file_text: str | None,
    repo_files: Mapping[str, str] | None = None,
    excluded_patterns: tuple[str, ...] = (),
) -> PinClassification:
    raise NotImplementedError
