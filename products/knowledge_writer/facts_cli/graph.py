"""Cross-product impact graph: port walks, code-reference callers, and procedure/use-case traversal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import limits
from .codes import load_register, resolve_facts_root
from .docsmap import extract_claim_sections, load_claims_from_docsmap, source_to_page_url
from .graph_callers import CallerRef, DefKey, LazySourceCallerIndex, bfs_callers, build_def_siblings
from .graph_ports import (
    CONSUMER_PORT_DIRS as CONSUMER_PORT_DIRS,
    PRODUCER_PORT_DIRS as PRODUCER_PORT_DIRS,
    PortEdge,
    bfs_ports,
    build_port_indices,
    index_all_links,
)
from .outline import ProductOutline, load_product_outline
from .schema import (
    CheckReachedClaim,
    Claim,
    ClaimState,
    Fact,
    FactsRegister,
    ImpactClaimHit,
    ImpactOutput,
    ImpactPage,
    ImpactSeamHit,
    ProcedureImpactHit,
    UseCaseImpactHit,
)
from .shards import fact_from_rows, load_product_rows


@dataclass(frozen=True, kw_only=True, slots=True)
class CrossProductGraph:
    facts_root: Path
    facts_by_code: Mapping[str, Fact]
    fact_product: Mapping[str, str]
    claims_by_product: Mapping[str, Mapping[str, Claim]]
    outlines: Mapping[str, ProductOutline]
    ref_callers: Mapping[str, tuple[CallerRef, ...]]
    has_links_files: bool
    def_siblings: Mapping[DefKey, tuple[str, ...]] = field(default_factory=dict)
    port_down: Mapping[str, tuple[PortEdge, ...]] = field(default_factory=dict)
    port_up: Mapping[str, tuple[PortEdge, ...]] = field(default_factory=dict)
    port_producers_by_key: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    products_with_port_links: frozenset[str] = frozenset()
    claim_sections_by_product: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True, slots=True)
class GraphWalkResult:
    downstream_facts: Mapping[str, tuple[str, ...]]
    upstream_facts: Mapping[str, tuple[str, ...]]
    procedures: tuple[ProcedureImpactHit, ...]
    use_cases: tuple[UseCaseImpactHit, ...]
    reached_claims: tuple[CheckReachedClaim, ...]


@dataclass(frozen=True, kw_only=True, slots=True)
class _ProcedureWalkResult:
    procedures: tuple[ProcedureImpactHit, ...]
    use_cases: tuple[UseCaseImpactHit, ...]
    claims: list[CheckReachedClaim]


def _discover_products(facts_root: Path, current_product: str | None) -> list[str]:
    names: set[str] = set()
    facts_parent = facts_root / "facts"
    if facts_parent.is_dir():
        names.update(p.name for p in facts_parent.iterdir() if p.is_dir())
    if current_product:
        names.add(current_product)
    return sorted(names)


def load_cross_product_graph(
    facts_dir: Path, *, current_product: str | None = None, register_override: FactsRegister | None = None
) -> CrossProductGraph:
    facts_root = resolve_facts_root(facts_dir)
    facts_by_code: dict[str, Fact] = {}
    fact_product: dict[str, str] = {}
    claims_by_product: dict[str, Mapping[str, Claim]] = {}
    claim_sections_by_product: dict[str, Mapping[str, tuple[str, ...]]] = {}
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
                claim_sections_by_product[prod] = extract_claim_sections(register_override.docsmap_meta)
            else:
                loaded_dm = load_claims_from_docsmap(facts_root, prod, dm, outline_refs=outline_refs)
                claims_by_product[prod] = loaded_dm.claims
                claim_sections_by_product[prod] = extract_claim_sections(loaded_dm.raw_docsmap)
        else:
            _, rows_by_code = load_product_rows(facts_root / "facts" / prod)
            prod_facts = {code: fact_from_rows(code, rows) for code, rows in rows_by_code.items()}
            if dm.is_file():
                loaded_dm = load_claims_from_docsmap(facts_root, prod, dm, outline_refs=outline_refs)
                claims_by_product[prod] = loaded_dm.claims
                claim_sections_by_product[prod] = extract_claim_sections(loaded_dm.raw_docsmap)
        for code, fact in prod_facts.items():
            facts_by_code[code] = fact
            fact_product[code] = prod

    indexed = index_all_links(facts_root)
    def_siblings = build_def_siblings(facts_by_code) if indexed.has_links_files else {}
    return CrossProductGraph(
        facts_root=facts_root,
        facts_by_code=facts_by_code,
        fact_product=fact_product,
        claims_by_product=claims_by_product,
        outlines=outlines,
        ref_callers=indexed.ref_callers,
        has_links_files=indexed.has_links_files,
        def_siblings=def_siblings,
        port_down=indexed.port_down,
        port_up=indexed.port_up,
        port_producers_by_key=indexed.port_producers_by_key,
        products_with_port_links=indexed.products_with_port_links,
        claim_sections_by_product=claim_sections_by_product,
    )


def _collect_product_procedures(outline: ProductOutline, seeds: Sequence[str]) -> list[ProcedureImpactHit]:
    hits: list[ProcedureImpactHit] = []
    seen: set[tuple[str, str]] = set()
    for proc in outline.procedures:
        matched_seed = next((s for s in seeds if s in proc.facts or s in proc.bridge_facts), None)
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
) -> tuple[list[UseCaseImpactHit], dict[str, frozenset[str]]]:
    sec_code_by_key: dict[tuple[str, str], str] = {
        (proc.code, proc.section_key): proc.section_code for proc in outline.procedures if proc.section_code
    }
    hits: list[UseCaseImpactHit] = []
    uc_sections: dict[str, frozenset[str]] = {}
    seen: set[str] = set()
    for uc in outline.use_cases:
        if uc.code in seen:
            continue
        matching_procs = [p for p in prod_procs if p.section_key == uc.home or p.section_key in uc.path]
        if not matching_procs:
            continue
        seen.add(uc.code)
        sec_tokens = {
            tok
            for p in matching_procs
            for tok in (sec_code_by_key.get((p.code, p.section_key), ""), p.section_key)
            if tok
        }
        uc_sections[uc.code] = frozenset(sec_tokens)
        hits.append(
            UseCaseImpactHit(
                code=uc.code,
                key=uc.key,
                goal=uc.goal,
                live_doc_pages=uc.live_doc_pages,
                via=(*matching_procs[0].via, f"uc:{uc.code}"),
            )
        )
    return hits, uc_sections


def _collect_use_case_claims(
    prod: str,
    claims_map: Mapping[str, Claim],
    claim_sections: Mapping[str, tuple[str, ...]],
    prod_ucs: Sequence[UseCaseImpactHit],
    uc_sections: Mapping[str, frozenset[str]],
    seed_set: frozenset[str],
) -> list[CheckReachedClaim]:
    out: list[CheckReachedClaim] = []
    seen_cids: set[str] = set()
    ordered = sorted(claims_map.values(), key=lambda c: (c.page, c.line, c.claim_id))
    by_page: dict[str, list[Claim]] = {}
    for claim in ordered:
        by_page.setdefault(claim.page, []).append(claim)
    for uc_hit in prod_ucs:
        target_urls = {source_to_page_url(p) for p in uc_hit.live_doc_pages}
        matched_secs = uc_sections.get(uc_hit.code, frozenset())
        for page_path, page_claims in by_page.items():
            first_url = page_claims[0].page_url or source_to_page_url(page_path)
            if first_url not in target_urls and page_path not in uc_hit.live_doc_pages:
                continue
            page_has_sections = any(claim_sections.get(c.claim_id) for c in page_claims)
            for claim in page_claims:
                if claim.claim_id in seen_cids or (set(claim.codes) & seed_set):
                    continue
                if (
                    page_has_sections
                    and matched_secs
                    and not (set(claim_sections.get(claim.claim_id, ())) & matched_secs)
                ):
                    continue
                seen_cids.add(claim.claim_id)
                out.append(
                    CheckReachedClaim(claim_id=claim.claim_id, via=uc_hit.via, product=prod, direction="procedure")
                )
    return out


def _walk_procedures_and_use_cases(
    graph: CrossProductGraph, seeds: Sequence[str], seed_set: frozenset[str]
) -> _ProcedureWalkResult:
    proc_hits: list[ProcedureImpactHit] = []
    uc_hits: list[UseCaseImpactHit] = []
    proc_claims: list[CheckReachedClaim] = []
    for prod, outline in sorted(graph.outlines.items()):
        prod_procs = _collect_product_procedures(outline, seeds)
        if not prod_procs:
            continue
        proc_hits.extend(prod_procs)
        prod_ucs, uc_sections = _collect_product_use_cases(outline, prod_procs)
        uc_hits.extend(prod_ucs)
        proc_claims.extend(
            _collect_use_case_claims(
                prod,
                graph.claims_by_product.get(prod, {}),
                graph.claim_sections_by_product.get(prod, {}),
                prod_ucs,
                uc_sections,
                seed_set,
            )
        )
    return _ProcedureWalkResult(procedures=tuple(proc_hits), use_cases=tuple(uc_hits), claims=proc_claims)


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
    shard_ports = build_port_indices(
        graph.facts_by_code, fact_product=graph.fact_product, excluded_products=graph.products_with_port_links
    )
    source_index = (
        LazySourceCallerIndex(graph.facts_by_code, source_dirs) if not graph.has_links_files and source_dirs else None
    )
    direct_callers = bfs_callers(
        graph.facts_by_code,
        graph.ref_callers,
        graph.def_siblings,
        graph.has_links_files,
        seeds,
        source_dirs,
        source_index=source_index,
    )

    down_seed_paths: dict[str, tuple[str, ...]] = {s: (s,) for s in seeds}
    for code, via in direct_callers.items():
        if (len(via) - 1) // 2 <= 2:
            down_seed_paths.setdefault(code, via)

    downstream = bfs_ports(
        graph.facts_by_code,
        graph.fact_product,
        graph.products_with_port_links,
        down_seed_paths,
        link_edges=graph.port_down,
        port_producers_by_key=graph.port_producers_by_key,
        allowed_dirs=PRODUCER_PORT_DIRS,
        opposite_index=shard_ports.consumers,
    )
    if downstream:
        down_depths = {c: (len(via) - 1) // 2 for c, via in downstream.items()}
        tail_callers = bfs_callers(
            graph.facts_by_code,
            graph.ref_callers,
            graph.def_siblings,
            graph.has_links_files,
            tuple(downstream),
            source_dirs,
            max_depth=3,
            seed_base_depths=down_depths,
            max_total_depth=limits.MAX_GRAPH_HOP_DEPTH,
            source_index=source_index,
        )
        for caller_code, tail_via in tail_callers.items():
            if caller_code not in seed_set and caller_code not in downstream and (anchor := tail_via[0]) in downstream:
                downstream[caller_code] = (*downstream[anchor], *tail_via[1:])

    upstream = bfs_ports(
        graph.facts_by_code,
        graph.fact_product,
        graph.products_with_port_links,
        {s: (s,) for s in seeds},
        link_edges=graph.port_up,
        port_producers_by_key=graph.port_producers_by_key,
        allowed_dirs=CONSUMER_PORT_DIRS,
        opposite_index=shard_ports.producers,
        gate_upstream_seeds=seeds,
    )
    for code, via in direct_callers.items():
        upstream.setdefault(code, via)

    proc_walk = _walk_procedures_and_use_cases(graph, seeds, seed_set)
    reached_claims = (
        *_collect_fact_reached_claims(graph, downstream, seed_set, "downstream"),
        *_collect_fact_reached_claims(graph, upstream, seed_set, "upstream"),
        *proc_walk.claims,
    )[: limits.MAX_REACHED_CLAIMS]
    return GraphWalkResult(
        downstream_facts=downstream,
        upstream_facts=upstream,
        procedures=proc_walk.procedures,
        use_cases=proc_walk.use_cases,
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
        if (reached_claim := graph.claims_by_product.get(rc.product, {}).get(rc.claim_id)) is not None:
            hits_by_page.setdefault((rc.product, reached_claim.page), []).append(
                ImpactClaimHit(
                    claim_id=reached_claim.claim_id,
                    line=reached_claim.line,
                    state=reached_claim.state,
                    text=reached_claim.text,
                    codes=reached_claim.codes,
                    cross_codes=reached_claim.cross_codes,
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
            if (existing_reg := mutated_others.get(rc.product)) is None:
                existing_reg = load_register(
                    facts_dir, rc.product, include_codes=False, include_claims=True, include_seams=False
                )
                mutated_others[rc.product] = existing_reg
            target_reg = existing_reg
        existing = target_reg.claims.get(rc.claim_id)
        if existing is not None and existing.state == ClaimState.FRESH:
            target_reg.claims[rc.claim_id] = replace(existing, state=ClaimState.STALE, prev_state=ClaimState.FRESH)
    return walk, mutated_others
