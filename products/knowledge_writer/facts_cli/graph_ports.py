"""Link-file and shard-fallback port indexing, telemetry `port_up` gating, and port BFS."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from . import limits
from .graph_callers import CallerRef
from .outline import load_all_links
from .schema import Fact, FactState

PRODUCER_PORT_DIRS: frozenset[str] = frozenset({"emit", "write"})
CONSUMER_PORT_DIRS: frozenset[str] = frozenset({"handle", "read", "guard"})
MAX_PORT_UP_PRODUCERS = 5

_TELEMETRY_PROP_RE = re.compile(r"\$ai_[A-Za-z0-9_]+")


class PortKey(NamedTuple):
    kind: str
    key: str


class PortEdge(NamedTuple):
    target: str
    hop: str


@dataclass(frozen=True, kw_only=True, slots=True)
class IndexedLinks:
    ref_callers: dict[str, tuple[CallerRef, ...]]
    port_down: dict[str, tuple[PortEdge, ...]]
    port_up: dict[str, tuple[PortEdge, ...]]
    port_producers_by_key: dict[str, tuple[str, ...]]
    products_with_port_links: frozenset[str]
    has_links_files: bool


@dataclass(frozen=True, kw_only=True, slots=True)
class PortIndices:
    producers: dict[PortKey, tuple[str, ...]]
    consumers: dict[PortKey, tuple[str, ...]]


def index_all_links(facts_root: Path) -> IndexedLinks:
    links, has_files = load_all_links(facts_root)
    if not has_files:
        return IndexedLinks(
            ref_callers={},
            port_down={},
            port_up={},
            port_producers_by_key={},
            products_with_port_links=frozenset(),
            has_links_files=False,
        )
    ref_raw: dict[str, set[CallerRef]] = {}
    down_raw: dict[str, set[PortEdge]] = {}
    up_raw: dict[str, set[PortEdge]] = {}
    prods_by_key: dict[str, set[str]] = {}
    port_products: set[str] = set()
    for link in links:
        if link.kind == "ref":
            ref_raw.setdefault(link.depends_on, set()).add(CallerRef(caller_code=link.dependent, ref_key=link.key))
        elif link.kind == "port":
            if link.product:
                port_products.add(link.product)
            down_raw.setdefault(link.depends_on, set()).add(PortEdge(target=link.dependent, hop=link.key))
            up_raw.setdefault(link.dependent, set()).add(PortEdge(target=link.depends_on, hop=link.key))
            prods_by_key.setdefault(link.key, set()).add(link.depends_on)
    return IndexedLinks(
        ref_callers={k: tuple(sorted(v)) for k, v in ref_raw.items()},
        port_down={k: tuple(sorted(v)) for k, v in down_raw.items()},
        port_up={k: tuple(sorted(v)) for k, v in up_raw.items()},
        port_producers_by_key={k: tuple(sorted(v)) for k, v in prods_by_key.items()},
        products_with_port_links=frozenset(port_products),
        has_links_files=True,
    )


def build_port_indices(
    facts_by_code: Mapping[str, Fact],
    *,
    fact_product: Mapping[str, str] | None = None,
    excluded_products: Collection[str] = (),
) -> PortIndices:
    producers_raw: dict[PortKey, set[str]] = {}
    consumers_raw: dict[PortKey, set[str]] = {}
    excluded = set(excluded_products)
    for code, fact in facts_by_code.items():
        if fact.state == FactState.RETIRED:
            continue
        if excluded and fact_product is not None and fact_product.get(code) in excluded:
            continue
        for port in fact.ports:
            pkey = PortKey(kind=port.kind, key=port.key)
            if port.direction in PRODUCER_PORT_DIRS:
                producers_raw.setdefault(pkey, set()).add(code)
            elif port.direction in CONSUMER_PORT_DIRS:
                consumers_raw.setdefault(pkey, set()).add(code)
    return PortIndices(
        producers={k: tuple(sorted(v)) for k, v in producers_raw.items()},
        consumers={k: tuple(sorted(v)) for k, v in consumers_raw.items()},
    )


def _seed_has_changed_telemetry_prop(facts_by_code: Mapping[str, Fact], seeds: Sequence[str], port_key: str) -> bool:
    event_tok = port_key.removeprefix("event:")
    for code in seeds:
        fact = facts_by_code.get(code)
        if fact is None:
            continue
        curr = {m.group(0) for p in fact.pins for m in _TELEMETRY_PROP_RE.finditer(p.quote) if m.group(0) != event_tok}
        if fact.prev_pins:
            prev = {
                m.group(0)
                for p in fact.prev_pins
                for m in _TELEMETRY_PROP_RE.finditer(p.quote)
                if m.group(0) != event_tok
            }
            if curr != prev:
                return True
        elif curr:
            return True
    return False


def _is_port_up_gated(hop: str, producer_count: int, facts_by_code: Mapping[str, Fact], seeds: Sequence[str]) -> bool:
    is_dollar_event = hop.startswith("event:$") or hop.startswith("$")
    if not is_dollar_event and producer_count <= MAX_PORT_UP_PRODUCERS:
        return False
    return not _seed_has_changed_telemetry_prop(facts_by_code, seeds, hop)


def _link_port_neighbors(
    curr: str,
    *,
    facts_by_code: Mapping[str, Fact],
    link_edges: Mapping[str, tuple[PortEdge, ...]],
    port_producers_by_key: Mapping[str, tuple[str, ...]],
    gate_upstream_seeds: Sequence[str] | None,
    seen_targets: set[tuple[str, str]],
    out: list[PortEdge],
) -> None:
    by_hop: dict[str, list[str]] = {}
    for edge in link_edges.get(curr, ()):
        by_hop.setdefault(edge.hop, []).append(edge.target)
    for hop, targets in by_hop.items():
        if gate_upstream_seeds is not None:
            pcount = max(len(targets), len(port_producers_by_key.get(hop, ())))
            if _is_port_up_gated(hop, pcount, facts_by_code, gate_upstream_seeds):
                continue
        for tgt in targets[: limits.MAX_PORT_FANOUT]:
            if tgt in facts_by_code and (tgt, hop) not in seen_targets:
                seen_targets.add((tgt, hop))
                out.append(PortEdge(target=tgt, hop=hop))


def _shard_port_neighbors(
    curr: str,
    *,
    facts_by_code: Mapping[str, Fact],
    fact_product: Mapping[str, str],
    products_with_port_links: frozenset[str],
    allowed_dirs: frozenset[str],
    opposite_index: Mapping[PortKey, tuple[str, ...]],
    gate_upstream_seeds: Sequence[str] | None,
    seen_targets: set[tuple[str, str]],
    out: list[PortEdge],
) -> None:
    if fact_product.get(curr) in products_with_port_links or (fact := facts_by_code.get(curr)) is None:
        return
    for port in fact.ports:
        if port.direction not in allowed_dirs:
            continue
        hop = f"{port.kind}:{port.key}"
        candidates = opposite_index.get(PortKey(kind=port.kind, key=port.key), ())
        if gate_upstream_seeds is not None and _is_port_up_gated(
            hop, len(candidates), facts_by_code, gate_upstream_seeds
        ):
            continue
        for nxt in candidates[: limits.MAX_PORT_FANOUT]:
            if (nxt, hop) not in seen_targets:
                seen_targets.add((nxt, hop))
                out.append(PortEdge(target=nxt, hop=hop))


def _port_neighbors_for_node(
    curr: str,
    *,
    facts_by_code: Mapping[str, Fact],
    fact_product: Mapping[str, str],
    products_with_port_links: frozenset[str],
    link_edges: Mapping[str, tuple[PortEdge, ...]],
    port_producers_by_key: Mapping[str, tuple[str, ...]],
    allowed_dirs: frozenset[str],
    opposite_index: Mapping[PortKey, tuple[str, ...]],
    gate_upstream_seeds: Sequence[str] | None,
) -> list[PortEdge]:
    out: list[PortEdge] = []
    seen_targets: set[tuple[str, str]] = set()
    _link_port_neighbors(
        curr,
        facts_by_code=facts_by_code,
        link_edges=link_edges,
        port_producers_by_key=port_producers_by_key,
        gate_upstream_seeds=gate_upstream_seeds,
        seen_targets=seen_targets,
        out=out,
    )
    _shard_port_neighbors(
        curr,
        facts_by_code=facts_by_code,
        fact_product=fact_product,
        products_with_port_links=products_with_port_links,
        allowed_dirs=allowed_dirs,
        opposite_index=opposite_index,
        gate_upstream_seeds=gate_upstream_seeds,
        seen_targets=seen_targets,
        out=out,
    )
    return out


def bfs_ports(
    facts_by_code: Mapping[str, Fact],
    fact_product: Mapping[str, str],
    products_with_port_links: frozenset[str],
    seed_paths: Mapping[str, tuple[str, ...]],
    *,
    link_edges: Mapping[str, tuple[PortEdge, ...]],
    port_producers_by_key: Mapping[str, tuple[str, ...]],
    allowed_dirs: frozenset[str],
    opposite_index: Mapping[PortKey, tuple[str, ...]],
    gate_upstream_seeds: Sequence[str] | None = None,
) -> dict[str, tuple[str, ...]]:
    visited: set[str] = set(seed_paths)
    reached: dict[str, tuple[str, ...]] = {}
    queue: deque[tuple[str, tuple[str, ...], int]] = deque(
        (code, path, (len(path) - 1) // 2) for code, path in seed_paths.items()
    )
    while queue and len(visited) < limits.MAX_GRAPH_VISITED_FACTS:
        curr, path, depth = queue.popleft()
        if depth >= limits.MAX_GRAPH_HOP_DEPTH:
            continue
        neighbors = _port_neighbors_for_node(
            curr,
            facts_by_code=facts_by_code,
            fact_product=fact_product,
            products_with_port_links=products_with_port_links,
            link_edges=link_edges,
            port_producers_by_key=port_producers_by_key,
            allowed_dirs=allowed_dirs,
            opposite_index=opposite_index,
            gate_upstream_seeds=gate_upstream_seeds,
        )
        for edge in neighbors:
            if len(visited) >= limits.MAX_GRAPH_VISITED_FACTS:
                break
            if edge.target not in visited:
                visited.add(edge.target)
                reached[edge.target] = (*path, edge.hop, edge.target)
                queue.append((edge.target, reached[edge.target], depth + 1))
    return reached
