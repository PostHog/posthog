"""Cross-product impact graph: port walks, code-reference callers, and procedure/use-case traversal."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import limits
from .codes import load_register, resolve_facts_root
from .docsmap import load_claims_from_docsmap, source_to_page_url
from .graph_callers import bfs_callers, build_def_siblings
from .outline import ProductOutline, load_all_links, load_product_outline
from .schema import (
    CheckReachedClaim,
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    FactState,
    ImpactClaimHit,
    ImpactOutput,
    ImpactPage,
    ImpactSeamHit,
    ProcedureImpactHit,
    UseCaseImpactHit,
)
from .shards import fact_from_rows, load_product_rows

PRODUCER_PORT_DIRS: frozenset[str] = frozenset({"emit", "write"})
CONSUMER_PORT_DIRS: frozenset[str] = frozenset({"handle", "read", "guard"})


@dataclass(frozen=True, kw_only=True, slots=True)
class CrossProductGraph:
    facts_root: Path
    facts_by_code: Mapping[str, Fact]
    fact_product: Mapping[str, str]
    claims_by_product: Mapping[str, Mapping[str, Claim]]
    outlines: Mapping[str, ProductOutline]
    ref_callers: Mapping[str, tuple[tuple[str, str], ...]]
    has_links_files: bool
    def_siblings: Mapping[tuple[str, str, str], tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True, slots=True)
class GraphWalkResult:
    downstream_facts: Mapping[str, tuple[str, ...]]
    upstream_facts: Mapping[str, tuple[str, ...]]
    procedures: tuple[ProcedureImpactHit, ...]
    use_cases: tuple[UseCaseImpactHit, ...]
    reached_claims: tuple[CheckReachedClaim, ...]


def _discover_products(facts_root: Path, current_product: str | None) -> list[str]:
    names: set[str] = set()
    facts_parent = facts_root / "facts"
    if facts_parent.is_dir():
        names.update(p.name for p in facts_parent.iterdir() if p.is_dir())
    if current_product:
        names.add(current_product)
    return sorted(names)


def _index_ref_links(facts_root: Path) -> tuple[dict[str, tuple[tuple[str, str], ...]], bool]:
    links, has_files = load_all_links(facts_root)
    if not has_files:
        return {}, False
    by_callee: dict[str, list[tuple[str, str]]] = {}
    seen: dict[str, set[tuple[str, str]]] = {}
    for link in links:
        if link.kind != "ref":
            continue
        pair = (link.dependent, link.key)
        bucket = seen.setdefault(link.depends_on, set())
        if pair not in bucket:
            bucket.add(pair)
            by_callee.setdefault(link.depends_on, []).append(pair)
    return {k: tuple(sorted(v)) for k, v in by_callee.items()}, True


def load_cross_product_graph(
    facts_dir: Path, *, current_product: str | None = None, register_override: FactsRegister | None = None
) -> CrossProductGraph:
    facts_root = resolve_facts_root(facts_dir)
    facts_by_code: dict[str, Fact] = {}
    fact_product: dict[str, str] = {}
    claims_by_product: dict[str, Mapping[str, Claim]] = {}
    outlines: dict[str, ProductOutline] = {}

    for prod in _discover_products(facts_root, current_product):
        if (facts_root / "outline" / prod).is_dir():
            outlines[prod] = load_product_outline(facts_root, prod)
        outline_refs = outlines[prod].section_refs if prod in outlines else None
        dm = facts_root / "data" / f"{prod}.docsmap.json"
        if register_override is not None and prod == current_product:
            prod_facts = register_override.facts
            if register_override.claims_loaded:
                claims_by_product[prod] = register_override.claims
            else:
                claims, _, _, _ = load_claims_from_docsmap(facts_root, prod, dm, outline_refs=outline_refs)
                claims_by_product[prod] = claims
        else:
            _, rows_by_code = load_product_rows(facts_root / "facts" / prod)
            prod_facts = {code: fact_from_rows(code, rows) for code, rows in rows_by_code.items()}
            if dm.is_file():
                claims, _, _, _ = load_claims_from_docsmap(facts_root, prod, dm, outline_refs=outline_refs)
                claims_by_product[prod] = claims
        for code, fact in prod_facts.items():
            facts_by_code[code] = fact
            fact_product[code] = prod

    ref_callers, has_links_files = _index_ref_links(facts_root)
    def_siblings = build_def_siblings(facts_by_code) if has_links_files else {}
    return CrossProductGraph(
        facts_root=facts_root,
        facts_by_code=facts_by_code,
        fact_product=fact_product,
        claims_by_product=claims_by_product,
        outlines=outlines,
        ref_callers=ref_callers,
        has_links_files=has_links_files,
        def_siblings=def_siblings,
    )


def _build_port_indices(
    facts_by_code: Mapping[str, Fact],
) -> tuple[dict[tuple[str, str], tuple[str, ...]], dict[tuple[str, str], tuple[str, ...]]]:
    producers_raw: dict[tuple[str, str], set[str]] = {}
    consumers_raw: dict[tuple[str, str], set[str]] = {}
    for code, fact in facts_by_code.items():
        if fact.state == FactState.RETIRED:
            continue
        for port in fact.ports:
            key = (port.kind, port.key)
            if port.direction in PRODUCER_PORT_DIRS:
                producers_raw.setdefault(key, set()).add(code)
            elif port.direction in CONSUMER_PORT_DIRS:
                consumers_raw.setdefault(key, set()).add(code)
    return {k: tuple(sorted(v)) for k, v in producers_raw.items()}, {
        k: tuple(sorted(v)) for k, v in consumers_raw.items()
    }


def _bfs_ports(
    facts_by_code: Mapping[str, Fact],
    seeds: Sequence[str],
    *,
    allowed_dirs: frozenset[str],
    opposite_index: Mapping[tuple[str, str], tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    visited: set[str] = set(seeds)
    reached: dict[str, tuple[str, ...]] = {}
    queue: deque[tuple[str, tuple[str, ...], int]] = deque((s, (s,), 0) for s in seeds)
    while queue and len(visited) < limits.MAX_GRAPH_VISITED_FACTS:
        curr, path, depth = queue.popleft()
        if depth >= limits.MAX_GRAPH_HOP_DEPTH or (fact := facts_by_code.get(curr)) is None:
            continue
        for port in fact.ports:
            if port.direction not in allowed_dirs:
                continue
            hop = f"{port.kind}:{port.key}"
            for nxt in opposite_index.get((port.kind, port.key), ())[: limits.MAX_PORT_FANOUT]:
                if len(visited) >= limits.MAX_GRAPH_VISITED_FACTS:
                    break
                if nxt not in visited:
                    visited.add(nxt)
                    reached[nxt] = (*path, hop, nxt)
                    queue.append((nxt, reached[nxt], depth + 1))
    return reached


def _collect_product_procedures(outline: ProductOutline, seeds: Sequence[str]) -> list[ProcedureImpactHit]:
    hits: list[ProcedureImpactHit] = []
    seen: set[tuple[str, str]] = set()
    for proc in outline.procedures:
        matched_seed = next((s for s in seeds if s in proc.facts), None)
        if matched_seed is None or (proc.code, proc.section_key) in seen:
            continue
        seen.add((proc.code, proc.section_key))
        hits.append(
            ProcedureImpactHit(
                code=proc.code,
                id=proc.id,
                section_key=proc.section_key,
                goal=proc.goal,
                via=(matched_seed, f"proc:{proc.code}"),
            )
        )
    return hits


def _collect_product_use_cases(
    outline: ProductOutline, prod_procs: Sequence[ProcedureImpactHit]
) -> list[UseCaseImpactHit]:
    hits: list[UseCaseImpactHit] = []
    seen: set[str] = set()
    for uc in outline.use_cases:
        if uc.code in seen:
            continue
        first_proc = next((p for p in prod_procs if p.section_key == uc.home or p.section_key in uc.path), None)
        if first_proc is None:
            continue
        seen.add(uc.code)
        hits.append(
            UseCaseImpactHit(
                code=uc.code,
                key=uc.key,
                goal=uc.goal,
                live_doc_pages=uc.live_doc_pages,
                via=(*first_proc.via, f"uc:{uc.code}"),
            )
        )
    return hits


def _collect_use_case_claims(
    prod: str, claims_map: Mapping[str, Claim], prod_ucs: Sequence[UseCaseImpactHit], seed_set: frozenset[str]
) -> list[CheckReachedClaim]:
    out: list[CheckReachedClaim] = []
    seen_cids: set[str] = set()
    ordered = sorted(claims_map.values(), key=lambda c: (c.page, c.line, c.claim_id))
    for uc_hit in prod_ucs:
        target_urls = {source_to_page_url(p) for p in uc_hit.live_doc_pages}
        for claim in ordered:
            if claim.claim_id in seen_cids or (set(claim.codes) & seed_set):
                continue
            claim_url = claim.page_url or source_to_page_url(claim.page)
            if claim_url in target_urls or claim.page in uc_hit.live_doc_pages:
                seen_cids.add(claim.claim_id)
                out.append(
                    CheckReachedClaim(claim_id=claim.claim_id, via=uc_hit.via, product=prod, direction="procedure")
                )
    return out


def _walk_procedures_and_use_cases(
    graph: CrossProductGraph, seeds: Sequence[str], seed_set: frozenset[str]
) -> tuple[tuple[ProcedureImpactHit, ...], tuple[UseCaseImpactHit, ...], list[CheckReachedClaim]]:
    proc_hits: list[ProcedureImpactHit] = []
    uc_hits: list[UseCaseImpactHit] = []
    proc_claims: list[CheckReachedClaim] = []
    for prod, outline in sorted(graph.outlines.items()):
        prod_procs = _collect_product_procedures(outline, seeds)
        if not prod_procs:
            continue
        proc_hits.extend(prod_procs)
        prod_ucs = _collect_product_use_cases(outline, prod_procs)
        uc_hits.extend(prod_ucs)
        proc_claims.extend(_collect_use_case_claims(prod, graph.claims_by_product.get(prod, {}), prod_ucs, seed_set))
    return tuple(proc_hits), tuple(uc_hits), proc_claims


def _collect_fact_reached_claims(
    graph: CrossProductGraph, reached_facts: Mapping[str, tuple[str, ...]], seed_set: frozenset[str], direction: str
) -> list[CheckReachedClaim]:
    if not reached_facts:
        return []
    out: list[CheckReachedClaim] = []
    for prod, claims_map in sorted(graph.claims_by_product.items()):
        for claim in sorted(claims_map.values(), key=lambda c: (c.page, c.line, c.claim_id)):
            if set(claim.codes) & seed_set:
                continue
            if paths := [reached_facts[c] for c in claim.codes if c in reached_facts]:
                best_via = min(paths, key=lambda p: (len(p), p))
                out.append(CheckReachedClaim(claim_id=claim.claim_id, via=best_via, product=prod, direction=direction))
    return out


def walk_impact_graph(
    graph: CrossProductGraph, seed_codes: Sequence[str], *, source_dirs: Mapping[str, Path] | None = None
) -> GraphWalkResult:
    seeds = tuple(dict.fromkeys(c for c in seed_codes if c in graph.facts_by_code))
    if not seeds:
        return GraphWalkResult(downstream_facts={}, upstream_facts={}, procedures=(), use_cases=(), reached_claims=())
    seed_set = frozenset(seeds)
    producers, consumers = _build_port_indices(graph.facts_by_code)

    downstream = _bfs_ports(graph.facts_by_code, seeds, allowed_dirs=PRODUCER_PORT_DIRS, opposite_index=consumers)
    upstream = _bfs_ports(graph.facts_by_code, seeds, allowed_dirs=CONSUMER_PORT_DIRS, opposite_index=producers)
    caller_hits = bfs_callers(
        graph.facts_by_code, graph.ref_callers, graph.def_siblings, graph.has_links_files, seeds, source_dirs
    )
    for code, via in caller_hits.items():
        upstream.setdefault(code, via)

    procedures, use_cases, proc_claims = _walk_procedures_and_use_cases(graph, seeds, seed_set)
    reached_claims = (
        *_collect_fact_reached_claims(graph, downstream, seed_set, "downstream"),
        *_collect_fact_reached_claims(graph, upstream, seed_set, "upstream"),
        *proc_claims,
    )[: limits.MAX_REACHED_CLAIMS]
    return GraphWalkResult(
        downstream_facts=downstream,
        upstream_facts=upstream,
        procedures=procedures,
        use_cases=use_cases,
        reached_claims=reached_claims,
    )


def compute_graph_impact(
    graph: CrossProductGraph,
    current_product: str,
    seed_codes: Sequence[str],
    *,
    source_dirs: Mapping[str, Path] | None = None,
) -> ImpactOutput:
    seeds = tuple(dict.fromkeys(seed_codes))
    seed_set = frozenset(seeds)
    walk = walk_impact_graph(graph, seeds, source_dirs=source_dirs)
    hits_by_page: dict[tuple[str, str], list[ImpactClaimHit]] = {}
    referenced_seams: set[str] = set()

    for prod, claims_map in sorted(graph.claims_by_product.items()):
        for claim in sorted(claims_map.values(), key=lambda c: (c.page, c.line, c.claim_id)):
            if direct_via := tuple(c for c in claim.codes if c in seed_set):
                hits_by_page.setdefault((prod, claim.page), []).append(
                    ImpactClaimHit(
                        claim_id=claim.claim_id,
                        line=claim.line,
                        state=claim.state,
                        text=claim.text,
                        codes=claim.codes,
                        cross_codes=claim.cross_codes,
                        via=direct_via,
                        direction="",
                    )
                )
                referenced_seams.update(claim.cross_codes)

    for rc in walk.reached_claims:
        if (claim := graph.claims_by_product.get(rc.product, {}).get(rc.claim_id)) is not None:
            hits_by_page.setdefault((rc.product, claim.page), []).append(
                ImpactClaimHit(
                    claim_id=claim.claim_id,
                    line=claim.line,
                    state=claim.state,
                    text=claim.text,
                    codes=claim.codes,
                    cross_codes=claim.cross_codes,
                    via=rc.via,
                    direction=rc.direction,
                )
            )

    pages = tuple(
        ImpactPage(
            page=page_path, product=prod, claims=tuple(sorted(hits, key=lambda h: (h.line, h.claim_id, h.direction)))
        )
        for (prod, page_path), hits in sorted(
            hits_by_page.items(), key=lambda kv: (0 if kv[0][0] == current_product else 1, kv[0][0], kv[0][1])
        )
    )
    seams = tuple(
        ImpactSeamHit(product=graph.fact_product[sc], code=sc, summary=graph.facts_by_code[sc].summary)
        for sc in sorted(referenced_seams)
        if sc in graph.facts_by_code
    )
    return ImpactOutput(pages=pages, seams=seams, procedures=walk.procedures, use_cases=walk.use_cases)


def apply_check_bubbling(
    facts_dir: Path,
    current_register: FactsRegister,
    invalidated_codes: Sequence[str],
    *,
    source_dirs: Mapping[str, Path] | None = None,
) -> tuple[GraphWalkResult, dict[str, FactsRegister]]:
    graph = load_cross_product_graph(
        facts_dir, current_product=current_register.product, register_override=current_register
    )
    walk = walk_impact_graph(graph, invalidated_codes, source_dirs=source_dirs)
    mutated_others: dict[str, FactsRegister] = {}
    for rc in walk.reached_claims:
        if rc.product == current_register.product:
            target_reg = current_register
        else:
            if (target_reg := mutated_others.get(rc.product)) is None:
                target_reg = load_register(
                    facts_dir, rc.product, include_codes=False, include_claims=True, include_seams=False
                )
                mutated_others[rc.product] = target_reg
        existing = target_reg.claims.get(rc.claim_id)
        if existing is not None and existing.state == ClaimState.FRESH:
            target_reg.claims[rc.claim_id] = replace(existing, state=ClaimState.STALE, prev_state=ClaimState.FRESH)
    return walk, mutated_others
