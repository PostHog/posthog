"""Bounded caller traversal: member-narrowed multi-fact sibling expansion and lazy source fallback."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from . import limits
from .codes import normalize_repo_key
from .git_io import read_text_bounded, resolve_safe_repo_path
from .schema import Fact, FactState, FactsValidationError
from .slicing import SymbolSlice, index_source_symbols, slice_symbol

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_UNCALLABLE_SYMBOLS = frozenset({"", "*", "<module>"})


class DefKey(NamedTuple):
    repo: str
    path: str
    symbol: str


class CallerRef(NamedTuple):
    caller_code: str
    ref_key: str


class DefSpan(NamedTuple):
    code: str
    repo: str
    path: str
    symbol: str


def build_def_siblings(facts_by_code: Mapping[str, Fact]) -> dict[DefKey, tuple[str, ...]]:
    raw: dict[DefKey, list[str]] = {}
    for code, fact in facts_by_code.items():
        if fact.state == FactState.RETIRED:
            continue
        seen_defs: set[DefKey] = set()
        for pin in fact.pins:
            if pin.symbol in _UNCALLABLE_SYMBOLS:
                continue
            dkey = DefKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol)
            if dkey not in seen_defs:
                seen_defs.add(dkey)
                raw.setdefault(dkey, []).append(code)
    return {k: tuple(sorted(v)) for k, v in raw.items() if len(v) > 1}


def _fact_mentions_member(fact: Fact, member: str) -> bool:
    for pin in fact.pins:
        if pin.symbol == member or pin.symbol.rsplit(".", 1)[-1] == member or member in _IDENT_RE.findall(pin.quote):
            return True
    return member in _IDENT_RE.findall(fact.summary)


def _edge_matches_sibling(
    curr_code: str,
    ref_key: str,
    symbol: str,
    siblings: Sequence[str],
    facts_by_code: Mapping[str, Fact],
) -> bool:
    sym_leaf = symbol.rsplit(".", 1)[-1]
    key_leaf = ref_key.rsplit(".", 1)[-1].strip()
    if not key_leaf or key_leaf == sym_leaf or ref_key == symbol:
        return True
    matched = {
        sib for sib in siblings if (f := facts_by_code.get(sib)) is not None and _fact_mentions_member(f, key_leaf)
    }
    return (curr_code in matched) if matched else True


def _collect_multi_def_callers(
    curr_code: str,
    symbol: str,
    bounded_siblings: Sequence[str],
    facts_by_code: Mapping[str, Fact],
    ref_callers: Mapping[str, tuple[CallerRef, ...]],
    seen: set[CallerRef],
    out: list[CallerRef],
) -> None:
    candidate_edges: list[CallerRef] = []
    seen_cand: set[CallerRef] = set()
    for sib in bounded_siblings:
        for edge in ref_callers.get(sib, ()):
            if edge not in seen_cand:
                seen_cand.add(edge)
                candidate_edges.append(edge)
    for edge in candidate_edges:
        if edge.caller_code == curr_code or edge in seen:
            continue
        if _edge_matches_sibling(curr_code, edge.ref_key, symbol, bounded_siblings, facts_by_code):
            seen.add(edge)
            out.append(edge)


def links_callers_for_fact(
    curr_code: str,
    facts_by_code: Mapping[str, Fact],
    ref_callers: Mapping[str, tuple[CallerRef, ...]],
    def_siblings: Mapping[DefKey, tuple[str, ...]],
) -> list[CallerRef]:
    fact = facts_by_code.get(curr_code)
    if fact is None:
        return []
    out: list[CallerRef] = []
    seen: set[CallerRef] = set()
    handled_defs: set[DefKey] = set()
    needs_direct = not fact.pins
    for pin in fact.pins:
        dkey = DefKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol)
        if dkey in handled_defs:
            continue
        handled_defs.add(dkey)
        siblings = def_siblings.get(dkey)
        if siblings is None:
            needs_direct = True
            continue
        bounded = siblings[: limits.MAX_SIBLING_EXPANSION_PER_DEF]
        if curr_code not in bounded:
            needs_direct = True
            continue
        _collect_multi_def_callers(curr_code, pin.symbol, bounded, facts_by_code, ref_callers, seen, out)
    if needs_direct:
        for edge in ref_callers.get(curr_code, ()):
            if edge.caller_code != curr_code and edge not in seen:
                seen.add(edge)
                out.append(edge)
    return sorted(out)[: limits.MAX_CALLERS_PER_SYMBOL]


def _resolve_repo_dir(source_dirs: Mapping[str, Path], repo: str) -> Path | None:
    direct = source_dirs.get(repo)
    if direct is not None and direct.is_dir():
        return direct
    norm = source_dirs.get(normalize_repo_key(repo))
    return norm if norm is not None and norm.is_dir() else None


def _read_safe_source(source_dirs: Mapping[str, Path], repo: str, rel_path: str) -> str | None:
    repo_dir = _resolve_repo_dir(source_dirs, repo)
    if repo_dir is None:
        return None
    try:
        fpath = resolve_safe_repo_path(repo_dir, rel_path)
        return (
            read_text_bounded(fpath, limits.MAX_SOURCE_FILE_BYTES, label=f"source {rel_path}")
            if fpath.is_file()
            else None
        )
    except FactsValidationError:
        return None


class LazySourceCallerIndex:
    def __init__(self, facts_by_code: Mapping[str, Fact], source_dirs: Mapping[str, Path]) -> None:
        self._facts_by_code = facts_by_code
        self._source_dirs = source_dirs
        self._ident_to_callers: dict[str, list[DefSpan]] | None = None

    def _ensure_built(self) -> dict[str, list[DefSpan]]:
        if self._ident_to_callers is not None:
            return self._ident_to_callers
        file_text_cache: dict[tuple[str, str], str | None] = {}
        file_sym_cache: dict[tuple[str, str], dict[str, SymbolSlice]] = {}
        ident_to_callers: dict[str, list[DefSpan]] = {}
        cap = limits.MAX_CALLERS_PER_SYMBOL
        for code, fact in sorted(self._facts_by_code.items()):
            if fact.state == FactState.RETIRED:
                continue
            for pin in fact.pins:
                norm_repo = normalize_repo_key(pin.repo)
                fkey = (norm_repo, pin.path)
                if fkey not in file_text_cache:
                    txt = _read_safe_source(self._source_dirs, pin.repo, pin.path)
                    file_text_cache[fkey] = txt
                    file_sym_cache[fkey] = (
                        {sl.symbol: sl for sl in index_source_symbols(pin.repo, pin.path, txt)}
                        if txt is not None
                        else {}
                    )
                if (txt := file_text_cache[fkey]) is None:
                    continue
                sl = file_sym_cache[fkey].get(pin.symbol) or slice_symbol(pin.repo, pin.path, txt, pin.symbol)
                if sl is None:
                    continue
                entry = DefSpan(code=code, repo=norm_repo, path=pin.path, symbol=pin.symbol)
                for tok in set(_IDENT_RE.findall(sl.text)):
                    bucket = ident_to_callers.setdefault(tok, [])
                    if len(bucket) < cap:
                        bucket.append(entry)
        self._ident_to_callers = ident_to_callers
        return ident_to_callers

    def callers_for_fact(self, fact: Fact) -> list[CallerRef]:
        callable_pins = [p for p in fact.pins if p.symbol not in _UNCALLABLE_SYMBOLS]
        if not callable_pins:
            return []
        ident_index = self._ensure_built()
        out: list[CallerRef] = []
        seen: set[CallerRef] = set()
        for pin in callable_pins:
            leaf = pin.symbol.rsplit(".", 1)[-1]
            callee_sig = DefKey(repo=normalize_repo_key(pin.repo), path=pin.path, symbol=pin.symbol)
            for span in ident_index.get(leaf, ()):
                if span.code == fact.code or DefKey(repo=span.repo, path=span.path, symbol=span.symbol) == callee_sig:
                    continue
                pair = CallerRef(caller_code=span.code, ref_key=pin.symbol)
                if pair not in seen:
                    seen.add(pair)
                    out.append(pair)
        return sorted(out)[: limits.MAX_CALLERS_PER_SYMBOL]


def bfs_callers(
    facts_by_code: Mapping[str, Fact],
    ref_callers: Mapping[str, tuple[CallerRef, ...]],
    def_siblings: Mapping[DefKey, tuple[str, ...]],
    has_links_files: bool,
    seeds: Sequence[str],
    source_dirs: Mapping[str, Path] | None,
    *,
    max_depth: int | None = None,
    seed_base_depths: Mapping[str, int] | None = None,
    max_total_depth: int | None = None,
    source_index: LazySourceCallerIndex | None = None,
) -> dict[str, tuple[str, ...]]:
    idx = (
        source_index
        if source_index is not None
        else (LazySourceCallerIndex(facts_by_code, source_dirs) if not has_links_files and source_dirs else None)
    )
    if not has_links_files and idx is None:
        return {}
    local_cap = max_depth if max_depth is not None else limits.MAX_GRAPH_HOP_DEPTH
    total_cap = max_total_depth if max_total_depth is not None else limits.MAX_GRAPH_HOP_DEPTH
    visited: set[str] = set(seeds)
    reached: dict[str, tuple[str, ...]] = {}
    queue: deque[tuple[str, tuple[str, ...], int, int]] = deque(
        (s, (s,), 0, seed_base_depths.get(s, 0) if seed_base_depths else 0) for s in seeds
    )
    while queue and len(visited) < limits.MAX_GRAPH_VISITED_FACTS:
        curr, path, depth, total_depth = queue.popleft()
        if depth >= local_cap or total_depth >= total_cap:
            continue
        if has_links_files:
            neighbors: Sequence[CallerRef] = links_callers_for_fact(curr, facts_by_code, ref_callers, def_siblings)
        else:
            fact = facts_by_code.get(curr)
            neighbors = idx.callers_for_fact(fact) if fact is not None and idx is not None else ()
        for edge in neighbors[: limits.MAX_CALLERS_PER_SYMBOL]:
            if len(visited) >= limits.MAX_GRAPH_VISITED_FACTS:
                break
            if edge.caller_code not in visited and edge.caller_code in facts_by_code:
                visited.add(edge.caller_code)
                reached[edge.caller_code] = (*path, f"ref:{edge.ref_key}", edge.caller_code)
                queue.append((edge.caller_code, reached[edge.caller_code], depth + 1, total_depth + 1))
    return reached
