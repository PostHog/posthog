"""Lazy `facts query` and `facts impact` subcommand handlers."""

from __future__ import annotations

from pathlib import Path

from .schema import FactsWorkspace, ImpactInput, ImpactOutput, QueryInput, QueryOutput


def _overlay_triaged_rows(rows_by_code: dict[str, list[dict[str, object]]], triaged_json: str | None) -> None:
    raise NotImplementedError


def _ensure_known_product(facts_root: Path, product: str, shards_dir: Path) -> None:
    raise NotImplementedError


def cmd_query(workspace: FactsWorkspace, payload: QueryInput) -> QueryOutput:
    raise NotImplementedError


def cmd_impact(workspace: FactsWorkspace, payload: ImpactInput) -> ImpactOutput:
    raise NotImplementedError
