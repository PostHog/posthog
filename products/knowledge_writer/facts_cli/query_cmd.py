"""Lazy `facts query` and `facts impact` subcommand handlers."""

from __future__ import annotations

import json
from pathlib import Path

from . import limits
from .codes import resolve_facts_root
from .graph import compute_graph_impact, load_cross_product_graph
from .schema import (
    FactState,
    FactsValidationError,
    FactsWorkspace,
    ImpactInput,
    ImpactOutput,
    QueryInput,
    QueryMatch,
    QueryOutput,
)
from .search import search_fact_rows
from .shards import fact_from_rows, load_product_rows

_TRIAGED_FACT_BUCKETS: tuple[tuple[str, str], ...] = (
    ("recheck_facts", FactState.RECHECK.value),
    ("stale_facts", FactState.STALE.value),
    ("gone_facts", FactState.GONE.value),
)


def _overlay_triaged_rows(rows_by_code: dict[str, list[dict[str, object]]], triaged_json: str | None) -> None:
    if not triaged_json or not triaged_json.strip():
        return
    try:
        parsed = json.loads(triaged_json)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    for key, target_state in _TRIAGED_FACT_BUCKETS:
        raw_codes = parsed.get(key)
        if not isinstance(raw_codes, list):
            continue
        for raw_code in raw_codes:
            code = str(raw_code)
            rows = rows_by_code.get(code)
            if not rows:
                continue
            current_state = str(rows[0].get("state") or FactState.FRESH.value)
            if current_state == FactState.FRESH.value:
                updated_first = {**rows[0], "state": target_state, "prev_state": FactState.FRESH.value}
                rows_by_code[code] = [updated_first, *rows[1:]]


def _ensure_known_product(facts_root: Path, product: str, shards_dir: Path) -> None:
    codes_file = facts_root / "data" / f"{product}.codes.yml"
    outline_dir = facts_root / "outline" / product
    if not shards_dir.is_dir() and not codes_file.is_file() and not outline_dir.is_dir():
        raise FactsValidationError(f"Unknown product register: {product!r} under {facts_root}")


def cmd_query(workspace: FactsWorkspace, payload: QueryInput) -> QueryOutput:
    facts_root = resolve_facts_root(workspace.facts_dir)
    shards_dir = facts_root / "facts" / payload.product
    _ensure_known_product(facts_root, payload.product, shards_dir)
    _, rows_by_code = load_product_rows(shards_dir)
    _overlay_triaged_rows(rows_by_code, workspace.triaged_state_json)
    capped_limit = max(1, min(payload.limit, limits.MAX_QUERY_LIMIT))
    bounded_text = payload.text[: limits.MAX_QUERY_TEXT_CHARS]
    matched_codes = search_fact_rows(
        rows_by_code,
        bounded_text,
        surfaces=payload.surfaces,
        states=payload.states,
        limit=capped_limit,
    )
    matches: list[QueryMatch] = []
    for code in matched_codes:
        fact = fact_from_rows(code, rows_by_code[code])
        matches.append(
            QueryMatch(
                code=fact.code,
                state=fact.state,
                surface=fact.surface,
                summary=fact.summary,
                flag=fact.flag,
                pins=fact.pins,
            )
        )
    return QueryOutput(matches=tuple(matches))


def cmd_impact(workspace: FactsWorkspace, payload: ImpactInput) -> ImpactOutput:
    facts_root = resolve_facts_root(workspace.facts_dir)
    _ensure_known_product(facts_root, payload.product, facts_root / "facts" / payload.product)
    graph = load_cross_product_graph(workspace.facts_dir, current_product=payload.product)
    return compute_graph_impact(graph, payload.product, payload.codes, source_dirs=workspace.source_dirs)
