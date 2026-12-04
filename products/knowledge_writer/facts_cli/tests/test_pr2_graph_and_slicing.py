from __future__ import annotations

import os
import json
import time
from pathlib import Path

import pytest

import yaml

from products.knowledge_writer.facts_cli import limits
from products.knowledge_writer.facts_cli.codes import (
    load_register,
    mint_fact_code,
    register_lock,
    repo_slug,
    resolve_product_prefix,
    retire_fact_code,
    save_register,
)
from products.knowledge_writer.facts_cli.docsmap import sync_merged_page_pieces, validate_register_completeness
from products.knowledge_writer.facts_cli.git_io import lcs_matched_target_indices, resolve_safe_repo_path
from products.knowledge_writer.facts_cli.graph import (
    apply_check_bubbling,
    compute_graph_impact,
    load_cross_product_graph,
    walk_impact_graph,
)
from products.knowledge_writer.facts_cli.mdx import diff_docs_against_base, split_mdx, strip_mdx_markup
from products.knowledge_writer.facts_cli.outline import load_all_links, load_product_links, load_product_outline
from products.knowledge_writer.facts_cli.schema import (
    Claim,
    ClaimState,
    Fact,
    FactPort,
    FactState,
    FactsValidationError,
    Pin,
    PinDeltaKind,
    SettledRunRecord,
    SettleOutcome,
)
from products.knowledge_writer.facts_cli.search import MD_LINK_RE, extract_query_tokens, search_fact_rows
from products.knowledge_writer.facts_cli.shards import (
    fact_from_rows,
    fact_to_rows,
    is_untouched_fact,
    save_product_shards,
)
from products.knowledge_writer.facts_cli.slicing import (
    PinClassification,
    SymbolSlice,
    aggregate_pin_classifications,
    classify_pin,
    find_unmapped_symbols,
    index_source_symbols,
    parse_unified_diff,
    quote_lies_on_added_line,
    slice_symbol,
)
from products.knowledge_writer.facts_cli.staged import (
    StagedFactsChange,
    dump_staged_change,
    load_staged_change,
    staged_runs_dir,
)

from .conftest import (
    BATCHING_GUIDE_PAGE,
    BILLING_PAGE,
    OVERVIEW_PAGE,
    PRODUCT,
    REPEATED_LINE,
    UNRELATED_GUIDE_PAGE,
    given_linked_workspace,
    given_procedure_workspace,
    given_workspace,
    make_fact_row,
    make_piece,
)


def test_outline_loads_procedures_use_cases_and_links(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)
    outline = load_product_outline(ws.facts_dir, PRODUCT)
    proc_codes = {p.code for p in outline.procedures}
    assert proc_codes == {"PROD-API-PR-01", "PROD-API-PR-02", "PROD-API-PR-99"}
    pr1 = next(p for p in outline.procedures if p.code == "PROD-API-PR-01")
    assert pr1.section_key == "sec-batch-limits"
    assert pr1.facts == ("PROD-API-F-0002",)
    uc_codes = {u.code for u in outline.use_cases}
    assert uc_codes == {"UC-1", "UC-99"}
    uc1 = next(u for u in outline.use_cases if u.code == "UC-1")
    assert "/docs/sample-product/guides/batching" in uc1.live_doc_pages

    missing = load_product_outline(ws.facts_dir, "nonexistent")
    assert missing.procedures == () and missing.use_cases == ()

    links_file = ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl"
    links_file.write_text(
        json.dumps(
            {"kind": "ref", "dependent": "PROD-PY-F-0111", "dependsOn": "PROD-PY-F-0110", "key": "zorblat_quota_floor"}
        )
        + "\n\n"
        + json.dumps(
            {
                "kind": "port",
                "dependent": "PROD-PY-F-0101",
                "dependsOn": "PROD-API-F-0002",
                "key": "config:MAX_BATCH_BYTES",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    loaded = load_product_links(ws.facts_dir, PRODUCT)
    assert len(loaded) == 2
    assert (
        loaded[0].kind == "ref" and loaded[0].dependent == "PROD-PY-F-0111" and loaded[0].depends_on == "PROD-PY-F-0110"
    )
    all_links, has_files = load_all_links(ws.facts_dir)
    assert has_files and all_links == loaded


def test_graph_downstream_upstream_both_and_cycle_walks(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    graph = load_cross_product_graph(ws.facts_dir)

    from_limit = walk_impact_graph(graph, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir})
    assert set(from_limit.downstream_facts) == {"PROD-PY-F-0101", "PROD-UI-F-0101", "PROD-PY-F-0104", "BIL-API-F-0001"}
    assert from_limit.downstream_facts["PROD-UI-F-0101"] == (
        "PROD-API-F-0002",
        "store:config:MAX_BATCH_BYTES",
        "PROD-PY-F-0101",
        "event:sync_chunk_planned",
        "PROD-UI-F-0101",
    )
    assert "PROD-PY-F-0102" not in from_limit.downstream_facts
    assert "PROD-PY-F-0103" not in from_limit.downstream_facts

    from_mid = walk_impact_graph(graph, ("PROD-PY-F-0101",), source_dirs={"app": ws.source_dir})
    assert set(from_mid.downstream_facts) == {"PROD-UI-F-0101"}
    assert set(from_mid.upstream_facts) == {"PROD-API-F-0002", "PROD-PY-F-0103"}
    assert "PROD-PY-F-0104" not in from_mid.downstream_facts and "PROD-PY-F-0104" not in from_mid.upstream_facts
    assert "BIL-API-F-0001" not in from_mid.downstream_facts and "BIL-API-F-0001" not in from_mid.upstream_facts

    from_handler = walk_impact_graph(graph, ("PROD-UI-F-0101",), source_dirs={"app": ws.source_dir})
    assert set(from_handler.upstream_facts) == {"PROD-PY-F-0101", "PROD-API-F-0002", "PROD-PY-F-0103"}

    cycle = walk_impact_graph(graph, ("PROD-UI-F-0102",), source_dirs={"app": ws.source_dir})
    assert cycle.downstream_facts == {"PROD-UI-F-0103": ("PROD-UI-F-0102", "event:sync_ping", "PROD-UI-F-0103")}
    assert cycle.upstream_facts == {"PROD-UI-F-0103": ("PROD-UI-F-0102", "event:sync_pong", "PROD-UI-F-0103")}


def test_graph_caller_crawl_source_fallback_and_links_file(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    graph = load_cross_product_graph(ws.facts_dir)

    full = walk_impact_graph(graph, ("PROD-PY-F-0110",), source_dirs={"app": ws.source_dir})
    assert full.upstream_facts == {
        "PROD-PY-F-0111": ("PROD-PY-F-0110", "ref:zorblat_quota_floor", "PROD-PY-F-0111"),
        "PROD-PY-F-0112": (
            "PROD-PY-F-0110",
            "ref:zorblat_quota_floor",
            "PROD-PY-F-0111",
            "ref:zorblat_quota_plan",
            "PROD-PY-F-0112",
        ),
    }
    assert "PROD-PY-F-0113" not in full.upstream_facts
    assert "PROD-PY-F-0114" not in full.upstream_facts

    caller_only = walk_impact_graph(graph, ("PROD-PY-F-0112",), source_dirs={"app": ws.source_dir})
    assert caller_only.upstream_facts == {} and caller_only.downstream_facts == {}

    links_file = ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl"
    links_file.write_text(
        json.dumps(
            {"kind": "ref", "dependent": "PROD-PY-F-0111", "dependsOn": "PROD-PY-F-0110", "key": "zorblat_quota_floor"}
        )
        + "\n",
        encoding="utf-8",
    )
    graph_with_links = load_cross_product_graph(ws.facts_dir)
    via_links = walk_impact_graph(graph_with_links, ("PROD-PY-F-0110",))
    assert via_links.upstream_facts == {
        "PROD-PY-F-0111": ("PROD-PY-F-0110", "ref:zorblat_quota_floor", "PROD-PY-F-0111")
    }


def test_graph_procedures_use_cases_and_live_doc_pages(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)
    graph = load_cross_product_graph(ws.facts_dir)

    report = compute_graph_impact(graph, PRODUCT, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir})
    assert [p.code for p in report.procedures] == ["PROD-API-PR-01", "PROD-API-PR-02"]
    assert [u.code for u in report.use_cases] == ["UC-1"]
    assert report.use_cases[0].via == ("PROD-API-F-0002", "proc:PROD-API-PR-01", "uc:UC-1")
    assert "/docs/sample-product/guides/batching" in report.use_cases[0].live_doc_pages

    page_map = {p.page: p.product for p in report.pages}
    assert page_map == {OVERVIEW_PAGE: PRODUCT, BATCHING_GUIDE_PAGE: PRODUCT}
    assert UNRELATED_GUIDE_PAGE not in page_map

    hits = {(c.claim_id, c.direction): c.via for p in report.pages for c in p.claims}
    assert hits[("CLM-002", "")] == ("PROD-API-F-0002",)
    for cid in ("CLM-001", "CLM-003", "CLM-004", "CLM-120"):
        assert hits[(cid, "procedure")] == ("PROD-API-F-0002", "proc:PROD-API-PR-01", "uc:UC-1")
    assert ("CLM-121", "procedure") not in hits


def test_apply_check_bubbling_updates_current_and_cross_product_registers(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)

    walk, mutated_others = apply_check_bubbling(
        ws.facts_dir, reg, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir}
    )
    assert set(mutated_others) == {"billing"}
    assert {rc.claim_id for rc in walk.reached_claims} == {"CLM-101", "CLM-102", "CLM-107", "CLM-201"}
    for cid in ("CLM-101", "CLM-102", "CLM-107"):
        assert reg.claims[cid].state == ClaimState.STALE
    for cid in ("CLM-103", "CLM-104", "CLM-105", "CLM-106"):
        assert reg.claims[cid].state == ClaimState.FRESH

    billing_reg = mutated_others["billing"]
    assert billing_reg.claims["CLM-201"].state == ClaimState.STALE
    assert billing_reg.claims["CLM-201"].page == BILLING_PAGE


def test_slicing_multi_language_declarations_and_yaml() -> None:
    go_src = "package store\n\nfunc (s *Store) Flush() error {\n    return nil\n}\n"
    go_sl = slice_symbol("app", "store.go", go_src, "Flush")
    assert go_sl is not None and go_sl.start_line == 3 and go_sl.end_line == 5

    swift_src = "public actor Queue {\n    mutating func push() {\n        return\n    }\n}\nextension Queue {\n}\n"
    swift_syms = {s.symbol for s in index_source_symbols("app", "queue.swift", swift_src)}
    assert {"Queue", "push"} <= swift_syms

    kotlin_src = "data class Config(val n: Int)\noverride suspend fun loadConfig() {\n    val x = 1\n}\n"
    kotlin_syms = {s.symbol for s in index_source_symbols("app", "config.kt", kotlin_src)}
    assert {"Config", "loadConfig"} <= kotlin_syms

    dart_src = "class Client {\n    factory Client.fromJson() {\n        return Client();\n    }\n}\n"
    assert slice_symbol("app", "client.dart", dart_src, "Client") is not None

    rust_src = "pub(crate) async fn borrow<'a>(x: &'a str) -> &'a str {\n    x\n}\n"
    rust_sl = slice_symbol("app", "lib.rs", rust_src, "borrow")
    assert rust_sl is not None and rust_sl.start_line == 1 and rust_sl.end_line == 3

    yml_src = "limits:\n  max_bytes: 5000\n  retry: true\n"
    yml_sl = slice_symbol("app", "config.yml", yml_src, "limits.max_bytes")
    assert yml_sl is not None and "5000" in yml_sl.text

    py_src = "LIMIT: int = 5\n\nclass Runner:\n    def run(self) -> int:\n        return LIMIT\n"
    assert slice_symbol("app", "runner.py", py_src, "LIMIT") is not None
    assert slice_symbol("app", "runner.py", py_src, "Runner.run") is not None


def test_slicing_diff_position_aggregation_and_unmapped_symbols() -> None:
    diff_text = (
        "diff --git a/src/a.rs b/src/a.rs\n"
        "--- a/src/a.rs\n"
        "+++ b/src/a.rs\n"
        "@@ -1,3 +1,6 @@\n"
        " pub fn first(payload: &[u8], event_tag: &str) -> bool {\n"
        f" {REPEATED_LINE}\n"
        " }\n"
        "+pub fn second(payload: &[u8], event_tag: &str) -> bool {\n"
        f"+{REPEATED_LINE}\n"
        "+}\n"
        "diff --git a/src/gone.py b/src/gone.py\n"
        "deleted file mode 100644\n"
        "--- a/src/gone.py\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-x = 1\n"
        "diff --git a/src/tests/t.py b/src/tests/t.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/src/tests/t.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_only():\n"
        "+    pass\n"
    )
    parsed = parse_unified_diff(diff_text)
    assert set(parsed.touched_paths) == {"src/a.rs", "src/gone.py", "src/tests/t.py"}
    assert parsed.files["src/gone.py"].is_deleted_file
    assert parsed.files["src/tests/t.py"].is_new_file
    assert parsed.files["src/a.rs"].added_lines == frozenset({4, 5, 6})

    src_a = (
        "pub fn first(payload: &[u8], event_tag: &str) -> bool {\n"
        f"{REPEATED_LINE}\n"
        "}\n"
        "pub fn second(payload: &[u8], event_tag: &str) -> bool {\n"
        f"{REPEATED_LINE}\n"
        "}\n"
    )
    first_sl = slice_symbol("app", "src/a.rs", src_a, "first")
    second_sl = slice_symbol("app", "src/a.rs", src_a, "second")
    assert first_sl is not None and second_sl is not None
    assert not quote_lies_on_added_line(first_sl, REPEATED_LINE.strip(), parsed)
    assert quote_lies_on_added_line(second_sl, REPEATED_LINE.strip(), parsed)

    pin = Pin(repo="app", path="src/a.rs", symbol="first", commit="abc", md5="0" * 32, quote=REPEATED_LINE.strip())
    live = [
        Fact(code="PROD-API-F-0001", state=FactState.FRESH, surface="api", kind="fact", summary="First", pins=(pin,))
    ]
    unmapped = find_unmapped_symbols(
        "app",
        parsed,
        {"src/a.rs": src_a, "src/tests/t.py": "def test_only():\n    pass\n"},
        live,
        excluded_patterns=("**/tests/**",),
    )
    assert [(u.path, u.symbol) for u in unmapped] == [("src/a.rs", "second")]

    def _cls(kind: PinDeltaKind) -> PinClassification:
        return PinClassification(kind=kind, pin=pin)

    assert aggregate_pin_classifications(()) == PinDeltaKind.SAME
    assert aggregate_pin_classifications((_cls(PinDeltaKind.GONE), _cls(PinDeltaKind.GONE))) == PinDeltaKind.GONE
    assert aggregate_pin_classifications((_cls(PinDeltaKind.GONE), _cls(PinDeltaKind.SAME))) == PinDeltaKind.STALE
    assert aggregate_pin_classifications((_cls(PinDeltaKind.GONE), _cls(PinDeltaKind.RECHECK))) == PinDeltaKind.STALE
    assert aggregate_pin_classifications((_cls(PinDeltaKind.STALE), _cls(PinDeltaKind.RECHECK))) == PinDeltaKind.STALE
    assert aggregate_pin_classifications((_cls(PinDeltaKind.RECHECK), _cls(PinDeltaKind.SAME))) == PinDeltaKind.RECHECK
    assert (
        aggregate_pin_classifications((_cls(PinDeltaKind.RELOCATED), _cls(PinDeltaKind.SAME))) == PinDeltaKind.RELOCATED
    )
    assert aggregate_pin_classifications((_cls(PinDeltaKind.SAME), _cls(PinDeltaKind.SAME))) == PinDeltaKind.SAME


def test_shards_multi_port_roundtrip_and_docsmap_sync(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    fact = reg.facts["PROD-PY-F-0101"]
    assert len(fact.pins) == 1
    assert fact.ports == (
        FactPort(kind="store", direction="read", key="config:MAX_BATCH_BYTES"),
        FactPort(kind="event", direction="emit", key="sync_chunk_planned"),
    )
    assert is_untouched_fact(fact)

    modified = Fact(
        code=fact.code,
        state=fact.state,
        surface=fact.surface,
        kind=fact.kind,
        summary=fact.summary,
        pins=fact.pins,
        ports=(FactPort(kind="store", direction="read", key="config:NEW_KEY"),),
        raw_rows=fact.raw_rows,
    )
    assert not is_untouched_fact(modified)
    rows = fact_to_rows(PRODUCT, modified, start_idx=0)
    rehydrated = fact_from_rows(modified.code, rows)
    assert len(rehydrated.pins) == 1 and rehydrated.ports == modified.ports

    page_path = ws.docs_dir / OVERVIEW_PAGE
    updated_mdx = page_path.read_text(encoding="utf-8") + "\nA new structural heading note.\n"
    page_path.write_text(updated_mdx, encoding="utf-8")
    pieces = split_mdx(OVERVIEW_PAGE, updated_mdx)
    new_line = pieces[-1].start_line
    new_claim = Claim(
        claim_id="CLM-999",
        page=OVERVIEW_PAGE,
        line=new_line,
        end_line=pieces[-1].end_line,
        text=pieces[-1].text,
        state=ClaimState.STRUCTURAL,
        codes=(),
        why="Navigation intro.",
    )
    reg.claims["CLM-999"] = new_claim
    sync_merged_page_pieces(reg, OVERVIEW_PAGE, pieces)
    save_register(ws.facts_dir, reg)

    raw_docsmap = json.loads((ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json").read_text(encoding="utf-8"))
    overview_entry = next(p for p in raw_docsmap["pages"] if p["source"] == OVERVIEW_PAGE)
    new_piece = next(p for p in overview_entry["pieces"] if p["lines"][0] == new_line)
    assert new_piece["claimCodes"] == []
    assert new_piece["state"] == "structural"
    assert new_piece["why"] == "Navigation intro."

    comp = validate_register_completeness(reg)
    assert comp.ok


def test_graph_sibling_expansion_shared_and_member_narrowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = given_workspace(tmp_path)
    enum_src = (
        "class BatchSourceKind:\n"
        '    GITHUB_WEBHOOK = "github"\n'
        '    SLACK_WEBHOOK = "slack"\n'
        '    LINEAR_WEBHOOK = "linear"\n'
    )
    shard = ws.facts_dir / "facts" / PRODUCT / "api.jsonl"
    existing = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
    extra_rows = [
        make_fact_row(
            fact_idx=201,
            fact_code="PROD-API-F-0201",
            path="src/enums.py",
            symbol="BatchSourceKind",
            claim="GitHub webhook batch source kind.",
            quote='GITHUB_WEBHOOK = "github"',
            slice_text=enum_src,
            end_line=4,
        ),
        make_fact_row(
            fact_idx=202,
            fact_code="PROD-API-F-0202",
            path="src/enums.py",
            symbol="BatchSourceKind",
            claim="Slack webhook batch source kind.",
            quote='SLACK_WEBHOOK = "slack"',
            slice_text=enum_src,
            end_line=4,
        ),
        make_fact_row(
            fact_idx=203,
            fact_code="PROD-API-F-0203",
            path="src/enums.py",
            symbol="BatchSourceKind",
            claim="Linear webhook batch source kind.",
            quote='LINEAR_WEBHOOK = "linear"',
            slice_text=enum_src,
            end_line=4,
        ),
        make_fact_row(
            fact_idx=210,
            fact_code="PROD-API-F-0210",
            path="src/dispatch.py",
            symbol="dispatch_any_source",
            claim="Dispatches all batch source kinds.",
            quote="def dispatch_any_source(kind: BatchSourceKind):",
            slice_text="def dispatch_any_source(kind: BatchSourceKind):\n    pass\n",
            end_line=2,
        ),
        make_fact_row(
            fact_idx=211,
            fact_code="PROD-API-F-0211",
            path="src/github_only.py",
            symbol="handle_github_hook",
            claim="Handles GitHub webhook payloads.",
            quote="if kind == BatchSourceKind.GITHUB_WEBHOOK:",
            slice_text="def handle_github_hook(kind):\n    if kind == BatchSourceKind.GITHUB_WEBHOOK:\n        pass\n",
            end_line=3,
        ),
    ]
    shard.write_text("".join(json.dumps(r) + "\n" for r in (*existing, *extra_rows)), encoding="utf-8")

    dm_path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    dm = json.loads(dm_path.read_text(encoding="utf-8"))
    dm["pages"].extend(
        [
            {
                "page": "/docs/sample-product/dispatch",
                "source": "contents/docs/sample-product/dispatch.mdx",
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id="sample-product/dispatch#p1",
                        claim_codes=["CLM-210"],
                        line=1,
                        end_line=1,
                        text="All batch source kinds flow through the dispatcher.",
                        facts=["PROD-API-F-0210"],
                    )
                ],
            },
            {
                "page": "/docs/sample-product/github",
                "source": "contents/docs/sample-product/github.mdx",
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id="sample-product/github#p1",
                        claim_codes=["CLM-211"],
                        line=1,
                        end_line=1,
                        text="GitHub webhook batches use the GitHub handler.",
                        facts=["PROD-API-F-0211"],
                    )
                ],
            },
        ]
    )
    dm_path.write_text(json.dumps(dm, indent=2) + "\n", encoding="utf-8")

    links_file = ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl"
    links_file.write_text(
        json.dumps(
            {"kind": "ref", "dependent": "PROD-API-F-0210", "dependsOn": "PROD-API-F-0201", "key": "BatchSourceKind"}
        )
        + "\n"
        + json.dumps(
            {
                "kind": "ref",
                "dependent": "PROD-API-F-0211",
                "dependsOn": "PROD-API-F-0201",
                "key": "BatchSourceKind.GITHUB_WEBHOOK",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    graph = load_cross_product_graph(ws.facts_dir)
    slack_walk = walk_impact_graph(graph, ("PROD-API-F-0202",))
    assert set(slack_walk.upstream_facts) == {"PROD-API-F-0210"}
    assert {c.claim_id for c in slack_walk.reached_claims} == {"CLM-210"}

    gh_walk = walk_impact_graph(graph, ("PROD-API-F-0201",))
    assert set(gh_walk.upstream_facts) == {"PROD-API-F-0210", "PROD-API-F-0211"}
    assert {c.claim_id for c in gh_walk.reached_claims} == {"CLM-210", "CLM-211"}

    monkeypatch.setattr(limits, "MAX_SIBLING_EXPANSION_PER_DEF", 1)
    capped_walk = walk_impact_graph(graph, ("PROD-API-F-0202",))
    assert capped_walk.upstream_facts == {}


def test_graph_bounds_and_file_search_and_staged_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = given_linked_workspace(tmp_path)
    graph = load_cross_product_graph(ws.facts_dir)

    monkeypatch.setattr(limits, "MAX_GRAPH_HOP_DEPTH", 1)
    hop1 = walk_impact_graph(graph, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir})
    assert "PROD-PY-F-0101" in hop1.downstream_facts and "PROD-UI-F-0101" not in hop1.downstream_facts

    monkeypatch.setattr(limits, "MAX_GRAPH_HOP_DEPTH", 6)
    monkeypatch.setattr(limits, "MAX_PORT_FANOUT", 1)
    fan1 = walk_impact_graph(graph, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir})
    assert len(fan1.downstream_facts) <= 2

    monkeypatch.setattr(limits, "MAX_PORT_FANOUT", 128)
    monkeypatch.setattr(limits, "MAX_REACHED_CLAIMS", 1)
    claim1 = walk_impact_graph(graph, ("PROD-API-F-0002",), source_dirs={"app": ws.source_dir})
    assert len(claim1.reached_claims) == 1

    monkeypatch.setattr(limits, "MAX_REACHED_CLAIMS", 500)
    links_file = ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl"
    links_file.write_text(
        json.dumps({"kind": "ref", "dependent": "PROD-PY-F-0111", "dependsOn": "PROD-PY-F-0110", "key": "k"}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(limits, "MAX_LINKS_FILE_BYTES", 16)
    with pytest.raises(FactsValidationError, match="exceeds"):
        load_all_links(ws.facts_dir)

    monkeypatch.setattr(limits, "MAX_LINKS_FILE_BYTES", 16 * 1024 * 1024)
    monkeypatch.setattr(limits, "MAX_LINKS_TOTAL_EDGES", 0)
    with pytest.raises(FactsValidationError, match="edges"):
        load_all_links(ws.facts_dir)

    monkeypatch.setattr(limits, "MAX_LINKS_TOTAL_EDGES", 250_000)
    links_file.write_text("{not-json\n", encoding="utf-8")
    with pytest.raises(FactsValidationError, match="Malformed JSON"):
        load_product_links(ws.facts_dir, PRODUCT)

    bad_version = tmp_path / "bad_ver.json"
    bad_version.write_text(json.dumps({"version": [], "product": PRODUCT, "run_id": "r1"}), encoding="utf-8")
    with pytest.raises(FactsValidationError, match="version"):
        load_staged_change(bad_version)

    bad_utf8 = tmp_path / "bad_utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(FactsValidationError, match="UTF-8"):
        load_staged_change(bad_utf8)

    empty_pin_form = tmp_path / "empty_pin.json"
    empty_pin_form.write_text(
        json.dumps(
            {"version": 1, "product": PRODUCT, "run_id": "r1", "staged": {"proposed": [{"code": "N1", "pins": [{}]}]}}
        ),
        encoding="utf-8",
    )
    parsed_forged = load_staged_change(empty_pin_form)
    assert parsed_forged.proposed[0].pins[0].quote == ""

    with pytest.raises(FactsValidationError, match="docs-base-present"):
        diff_docs_against_base(ws.docs_dir, "--exec=id", ("contents/docs/sample-product",))

    with pytest.raises(FactsValidationError, match="Unsafe repository path"):
        resolve_safe_repo_path(ws.docs_dir, "../escape.mdx")
    with pytest.raises(FactsValidationError, match="Unsafe repository path"):
        resolve_safe_repo_path(ws.docs_dir, "/etc/passwd")

    monkeypatch.setattr(limits, "MAX_MDX_LCS_CELLS", 4)
    matched = lcs_matched_target_indices(["a", "b", "c", "d"], ["a", "x", "c", "d"])
    assert matched == {0, 2, 3}

    huge_digits = "9" * 5_000
    exact, general = extract_query_tokens(f"batch {huge_digits} limit")
    assert exact or general
    rows_map = {"PROD-API-F-0002": [{"fact_idx": 0, "symbol": "MAX_BATCH_BYTES", "claim": "5 MB limit"}]}
    res = search_fact_rows(rows_map, f"MAX_BATCH_BYTES {huge_digits}", limit=999_999)
    assert res == ("PROD-API-F-0002",)

    cache: dict[tuple[str, str], tuple[SymbolSlice, ...]] = {}
    pin = Pin(repo="app", path="missing.py", symbol="foo", commit="c1", md5="0" * 32, quote="x")
    cls = classify_pin(
        pin, head_commit="c2", file_text=None, repo_files={"a.py": "def foo():\n    x = 1\n"}, symbol_cache=cache
    )
    assert cls.kind == PinDeltaKind.RELOCATED and ("app", "a.py") in cache

    with pytest.raises(FactsValidationError, match="Invalid fact state"):
        fact_from_rows("PROD-API-F-9999", [{"fact_code": "PROD-API-F-9999", "state": "bogus"}])
    (ws.facts_dir / "data" / f"{PRODUCT}.codes.yml").write_text(":::bad-yaml: [\n", encoding="utf-8")
    with pytest.raises(FactsValidationError, match="Malformed YAML"):
        load_register(ws.facts_dir, PRODUCT)


def test_resolve_safe_repo_path_rejects_noncanonical_and_symlinks(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    guide = docs / "contents/docs/guide.mdx"
    guide.parent.mkdir(parents=True)
    guide.write_text("Hello world.\n", encoding="utf-8")
    outside = docs / "outside.mdx"
    outside.write_text("Outside.\n", encoding="utf-8")

    assert resolve_safe_repo_path(docs, "contents/docs/guide.mdx") == guide.resolve()
    for bad in (
        "",
        ".",
        "..",
        "./contents/docs/guide.mdx",
        "contents//docs/guide.mdx",
        "contents/docs/./guide.mdx",
        "contents\\docs\\guide.mdx",
        "contents/docs/guide.mdx/",
    ):
        with pytest.raises(FactsValidationError, match="Unsafe repository path"):
            resolve_safe_repo_path(docs, bad)

    file_link = docs / "contents/docs/link.mdx"
    os.symlink(outside, file_link)
    dir_link = docs / "contents/docs/sublink"
    os.symlink(guide.parent, dir_link)
    with pytest.raises(FactsValidationError, match="Symlink repository path rejected"):
        resolve_safe_repo_path(docs, "contents/docs/link.mdx")
    with pytest.raises(FactsValidationError, match="Symlink repository path rejected"):
        resolve_safe_repo_path(docs, "contents/docs/sublink/guide.mdx")


def test_mdx_and_search_regexes_avoid_quadratic_redos() -> None:
    assert strip_mdx_markup("See [link](https://example.com) and <!-- hidden --> `foo<Bar>`") == "See link and foo<Bar>"
    assert MD_LINK_RE.sub("", "Go [here](https://example.com/a_(b)) now") == "Go  now"

    for payload in (
        "[" * 50_000,
        "<" * 50_000,
        "<a" * 25_000,
        "<!--" * 10_000,
        "<!--" * 5_000 + "-->" + "<!--" * 5_000,
        "`" * 50_000,
        "``a`" * 10_000,
        "![" * 25_000,
        "[](" * 25_000,
    ):
        t0 = time.perf_counter()
        strip_mdx_markup(payload)
        assert time.perf_counter() - t0 < 0.5

    for payload in ("[" * 50_000, "[](/a" * 10_000, "[](/()" * 5_000, "[](/" + "(" * 25_000):
        t0 = time.perf_counter()
        MD_LINK_RE.sub("", payload)
        assert time.perf_counter() - t0 < 0.5

    t0 = time.perf_counter()
    split_mdx("doc.mdx", "<Callout " * 10_000 + "\n")
    assert time.perf_counter() - t0 < 0.5


def test_slicing_ts_array_return_type_brace_methods_and_no_substring_fallback() -> None:
    ts_fn = (
        "function normalizePrompts(\n"
        "    promptConfigs: PromptConfig[],\n"
        "    models: string[]\n"
        "): PromptConfig[] {\n"
        "    return promptConfigs.filter((p) => models.includes(p.id))\n"
        "}\n"
    )
    fn_sl = slice_symbol("app", "logic.ts", ts_fn, "normalizePrompts")
    assert fn_sl is not None and (fn_sl.start_line, fn_sl.end_line) == (1, 6)
    assert "promptConfigs.filter" in fn_sl.text

    ts_cls = (
        "export interface BlobStore {\n"
        "    ensureStored(id: number): Promise<string>\n"
        "}\n"
        "export class S3BlobStore implements BlobStore {\n"
        "    private key(id: number): string {\n"
        "        return `k/${id}`\n"
        "    }\n"
        "    private async ensureStoredS3(\n"
        "        teamId: number,\n"
        "        blob: { hash: string; bytes: Buffer }\n"
        "    ): Promise<string> {\n"
        "        const key = this.key(teamId)\n"
        "        return `${key}/${blob.hash}`\n"
        "    }\n"
        "}\n"
    )
    cls_sl = slice_symbol("app", "blob-store.ts", ts_cls, "S3BlobStore.ensureStoredS3")
    assert cls_sl is not None and (cls_sl.start_line, cls_sl.end_line) == (8, 14)
    assert cls_sl.kind == "method"
    assert "private key" not in cls_sl.text
    assert slice_symbol("app", "blob-store.ts", ts_cls, "S3BlobStore.this") is None

    rust_impl = "pub struct Store {}\nimpl Store {\n    pub fn flush(&self) -> usize {\n        42\n    }\n}\n"
    rs_sl = slice_symbol("app", "store.rs", rust_impl, "Store.flush")
    assert rs_sl is not None and (rs_sl.start_line, rs_sl.end_line) == (3, 5)
    assert slice_symbol("app", "store.rs", rust_impl, "Store.self") is None

    py_src = "class UserViewSet:\n    def list(self):\n        return self\n"
    assert slice_symbol("app", "views.py", py_src, "UserViewSet.self") is None
    assert slice_symbol("app", "views.py", py_src, "UserViewSet.deleted") is None


def test_graph_port_links_chained_walks_port_up_gate_and_section_filtering(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)
    shard = ws.facts_dir / "facts" / PRODUCT / "api.jsonl"
    existing = [json.loads(line) for line in shard.read_text(encoding="utf-8").splitlines() if line.strip()]
    extra_rows = [
        make_fact_row(
            fact_idx=301,
            fact_code="PROD-API-F-0301",
            path="src/chain.py",
            symbol="helper_leaf",
            claim="Computes feedback payload.",
            quote="return payload",
            slice_text="def helper_leaf():\n    return payload\n",
            end_line=2,
            port_kind="store",
            port_dir="write",
            port_key="noisy:IGNORED_WHEN_PORT_LINKS_EXIST",
        ),
        make_fact_row(
            fact_idx=302,
            fact_code="PROD-API-F-0302",
            path="src/chain.py",
            symbol="emit_feedback",
            claim="Emits feedback event.",
            quote="emit('$custom_feedback')",
            slice_text="def emit_feedback():\n    helper_leaf()\n",
            end_line=2,
        ),
        make_fact_row(
            fact_idx=303,
            fact_code="PROD-API-F-0303",
            path="src/chain.py",
            symbol="handle_feedback",
            claim="Handles feedback event.",
            quote="on('$custom_feedback')",
            slice_text="def handle_feedback():\n    pass\n",
            end_line=2,
        ),
        make_fact_row(
            fact_idx=304,
            fact_code="PROD-API-F-0304",
            path="src/chain.py",
            symbol="render_feedback",
            claim="Renders handled feedback.",
            quote="handle_feedback()",
            slice_text="def render_feedback():\n    return handle_feedback()\n",
            end_line=2,
        ),
        make_fact_row(
            fact_idx=305,
            fact_code="PROD-API-F-0305",
            path="src/chain.py",
            symbol="other_emitter",
            claim="Second producer on same feedback port.",
            quote="emit('$custom_feedback')",
            slice_text="def other_emitter():\n    pass\n",
            end_line=2,
        ),
        make_fact_row(
            fact_idx=306,
            fact_code="PROD-API-F-0306",
            path="src/chain.py",
            symbol="noisy_shard_reader",
            claim="Shard-only reader ignored when links.jsonl has port rows.",
            quote="read_noisy()",
            slice_text="def noisy_shard_reader():\n    pass\n",
            end_line=2,
            port_kind="store",
            port_dir="read",
            port_key="noisy:IGNORED_WHEN_PORT_LINKS_EXIST",
        ),
        make_fact_row(
            fact_idx=307,
            fact_code="PROD-API-F-0307",
            path="src/chain.py",
            symbol="handle_ai_prop",
            claim="Reads $ai_input_tokens from $ai_generation.",
            quote='props.get("$ai_input_tokens")',
            slice_text='def handle_ai_prop(props):\n    return props.get("$ai_input_tokens")\n',
            end_line=2,
        ),
        make_fact_row(
            fact_idx=308,
            fact_code="PROD-API-F-0308",
            path="src/chain.py",
            symbol="handle_ai_plain",
            claim="Handles $ai_generation without property check.",
            quote='if event == "$ai_generation":',
            slice_text='def handle_ai_plain(event):\n    if event == "$ai_generation": pass\n',
            end_line=2,
        ),
    ]
    shard.write_text("".join(json.dumps(r) + "\n" for r in (*existing, *extra_rows)), encoding="utf-8")

    links_rows = [
        {"kind": "ref", "dependent": "PROD-API-F-0302", "dependsOn": "PROD-API-F-0301", "key": "helper_leaf"},
        {
            "kind": "port",
            "dependent": "PROD-API-F-0303",
            "dependsOn": "PROD-API-F-0302",
            "key": "event:$custom_feedback",
        },
        {
            "kind": "port",
            "dependent": "PROD-API-F-0303",
            "dependsOn": "PROD-API-F-0305",
            "key": "event:$custom_feedback",
        },
        {"kind": "ref", "dependent": "PROD-API-F-0304", "dependsOn": "PROD-API-F-0303", "key": "handle_feedback"},
        {"kind": "port", "dependent": "PROD-API-F-0307", "dependsOn": "PROD-API-F-0302", "key": "event:$ai_generation"},
        {"kind": "port", "dependent": "PROD-API-F-0308", "dependsOn": "PROD-API-F-0302", "key": "event:$ai_generation"},
    ]
    (ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in links_rows), encoding="utf-8"
    )

    graph = load_cross_product_graph(ws.facts_dir)
    chained = walk_impact_graph(graph, ("PROD-API-F-0301",))
    # ref_up (0301 -> 0302) -> port_down (0302 -> 0303) -> ref_up (0303 -> 0304)
    assert chained.downstream_facts["PROD-API-F-0303"] == (
        "PROD-API-F-0301",
        "ref:helper_leaf",
        "PROD-API-F-0302",
        "event:$custom_feedback",
        "PROD-API-F-0303",
    )
    assert chained.downstream_facts["PROD-API-F-0304"] == (
        "PROD-API-F-0301",
        "ref:helper_leaf",
        "PROD-API-F-0302",
        "event:$custom_feedback",
        "PROD-API-F-0303",
        "ref:handle_feedback",
        "PROD-API-F-0304",
    )
    # Never chains port_down -> port_up back to sibling producer 0305, and ignores noisy shard port 0306
    assert "PROD-API-F-0305" not in chained.downstream_facts and "PROD-API-F-0305" not in chained.upstream_facts
    assert "PROD-API-F-0306" not in chained.downstream_facts

    # $-event port_up is gated without changed $ai_* property token, allowed when $ai_* prop is in seed quote
    gated_up = walk_impact_graph(graph, ("PROD-API-F-0308",))
    assert "PROD-API-F-0302" not in gated_up.upstream_facts
    prop_up = walk_impact_graph(graph, ("PROD-API-F-0307",))
    assert "PROD-API-F-0302" in prop_up.upstream_facts

    # High-fanout (>5 producers) non-$ port also gates port_up
    fan_links = [
        {"kind": "port", "dependent": "PROD-API-F-0303", "dependsOn": f"PROD-API-F-03{i:02d}", "key": "store:hot_key"}
        for i in range(10, 16)
    ]
    fan_rows = [
        make_fact_row(
            fact_idx=310 + idx,
            fact_code=f"PROD-API-F-03{i:02d}",
            path="src/fan.py",
            symbol=f"emit_{i}",
            claim=f"Hot producer {i}.",
            quote=f"emit({i})",
            slice_text=f"def emit_{i}():\n    emit({i})\n",
            end_line=2,
        )
        for idx, i in enumerate(range(10, 16))
    ]
    shard.write_text("".join(json.dumps(r) + "\n" for r in (*existing, *extra_rows, *fan_rows)), encoding="utf-8")
    (ws.facts_dir / "data" / f"{PRODUCT}.links.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in (*links_rows, *fan_links)), encoding="utf-8"
    )
    graph_fan = load_cross_product_graph(ws.facts_dir)
    hot_up = walk_impact_graph(graph_fan, ("PROD-API-F-0303",))
    assert not any(f"PROD-API-F-03{i:02d}" in hot_up.upstream_facts for i in range(10, 16))

    # Section-code filtering on UC.live_doc_pages + proc.bridge_facts
    ch_path = ws.facts_dir / "outline" / PRODUCT / "ch-01-batching.yml"
    ch_doc = yaml.safe_load(ch_path.read_text(encoding="utf-8"))
    ch_doc["sections"][0]["procedures"][0]["bridge_facts"] = ["PROD-API-F-0301"]
    ch_path.write_text(yaml.safe_dump(ch_doc, sort_keys=False), encoding="utf-8")

    dm_path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    dm = json.loads(dm_path.read_text(encoding="utf-8"))
    for pg in dm["pages"]:
        if pg["source"] == OVERVIEW_PAGE:
            for pc in pg["pieces"]:
                if pc["claimCodes"] == ["CLM-001"]:
                    pc["sections"] = ["PROD-1.1"]
                elif pc["claimCodes"] == ["CLM-003"]:
                    pc["sections"] = ["PROD-1.2"]
    dm_path.write_text(json.dumps(dm, indent=2) + "\n", encoding="utf-8")

    graph2 = load_cross_product_graph(ws.facts_dir)
    walk_bridge = walk_impact_graph(graph2, ("PROD-API-F-0301",))
    assert any(p.code == "PROD-API-PR-01" for p in walk_bridge.procedures)
    proc_cids = {rc.claim_id for rc in walk_bridge.reached_claims if rc.direction == "procedure"}
    assert "CLM-001" in proc_cids
    assert "CLM-003" not in proc_cids
    # Batching guide page has empty sections -> falls back to all claims on that page
    assert "CLM-120" in proc_cids


def test_surface_traversal_prefix_ownership_repo_slug_pins_pseq_lock_and_prose_retire(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)

    # Surface traversal refusal in fact_from_rows, mint_fact_code, and save_product_shards
    reg = load_register(ws.facts_dir, PRODUCT)
    for bad_surf in ("../evil", "api/sub", "api-bad", ""):
        with pytest.raises(FactsValidationError, match="Invalid surface"):
            fact_from_rows("PROD-API-F-9000", [{"fact_code": "PROD-API-F-9000", "surface": bad_surf}])
        with pytest.raises(FactsValidationError, match="Invalid surface"):
            mint_fact_code(reg, bad_surf)
    bad_fact = Fact(
        code="PROD-API-F-9001",
        state=FactState.FRESH,
        surface="../escape",
        summary="bad",
        pins=(),
    )
    reg.facts["PROD-API-F-9001"] = bad_fact
    with pytest.raises(FactsValidationError, match="Invalid surface"):
        save_product_shards(ws.facts_dir / "facts" / PRODUCT, reg)
    del reg.facts["PROD-API-F-9001"]

    # repo_slug helper
    assert repo_slug("app", {"app": "acme/app"}) == "acme/app"
    assert repo_slug("posthog") == "PostHog/posthog"
    assert repo_slug("posthog-com") == "PostHog/posthog.com"
    assert repo_slug("  acme/custom  ") == "acme/custom"

    # Unified prefix ownership: tool.yml wins and disagreement triggers completeness error
    (ws.facts_dir / "public-tools.yml").write_text(
        f"tools:\n  - slug: {PRODUCT}\n    code: WRONG\n  - slug: billing\n    code: BIL\n", encoding="utf-8"
    )
    assert resolve_product_prefix(ws.facts_dir, PRODUCT) == "PROD"
    assert resolve_product_prefix(ws.facts_dir, "billing") == "BIL"
    reg_mismatch = load_register(ws.facts_dir, PRODUCT)
    comp_err = validate_register_completeness(reg_mismatch)
    assert not comp_err.ok and any("Prefix mismatch" in e for e in comp_err.errors)
    comp_err2 = validate_register_completeness(reg, facts_dir=ws.facts_dir)
    assert not comp_err2.ok and any("Prefix mismatch" in e for e in comp_err2.errors)
    (ws.facts_dir / "public-tools.yml").unlink()

    # Per-product commits: docsmap pins win over repos.yml legacy commit, save preserves other repos' commits
    (ws.facts_dir / "repos.yml").write_text(
        "app:\n  repo: acme/app\n  commit: legacy000\nother:\n  repo: acme/other\n  commit: other999\n",
        encoding="utf-8",
    )
    reg_pins = load_register(ws.facts_dir, PRODUCT)
    assert reg_pins.repos["app"] == "base0001"
    assert reg_pins.repos["other"] == "other999"
    reg_pins.repos["app"] = "prod_updated_sha"
    reg_pins.repo_slugs["sdk"] = "acme/sdk"

    # #p{seq} non-collision across existing structural (#p0, #p1) and claimed pieces
    reg_pins.claims["CLM-EXTRA-1"] = Claim(
        claim_id="CLM-EXTRA-1",
        page=OVERVIEW_PAGE,
        line=40,
        end_line=40,
        state=ClaimState.FRESH,
        text="Brand new extra claim.",
        codes=("PROD-API-F-0001",),
    )

    # Staged runs preservation: other runs' json files are NOT deleted when staged_runs is empty
    runs_dir = staged_runs_dir(ws.facts_dir, PRODUCT)
    runs_dir.mkdir(parents=True, exist_ok=True)
    other_run = runs_dir / "run-other.json"
    settled_run = runs_dir / "run-settled.json"
    dump_staged_change(StagedFactsChange(version=1, product=PRODUCT, run_id="run-other"), other_run)
    dump_staged_change(StagedFactsChange(version=1, product=PRODUCT, run_id="run-settled"), settled_run)
    reg_pins.staged_runs = {}
    reg_pins.settled_runs["run-settled"] = SettledRunRecord(
        run_id="run-settled", pr=7, outcome=SettleOutcome.MERGED, settled_at="2026-12-03"
    )
    with register_lock(ws.facts_dir, PRODUCT):
        save_register(ws.facts_dir, reg_pins)
    assert other_run.is_file()
    assert not settled_run.exists()

    saved_repos = yaml.safe_load((ws.facts_dir / "repos.yml").read_text(encoding="utf-8"))
    assert saved_repos["app"]["commit"] == "legacy000"
    assert saved_repos["other"]["commit"] == "other999"
    assert saved_repos["sdk"] == {"repo": "acme/sdk"}

    saved_dm = json.loads((ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json").read_text(encoding="utf-8"))
    assert saved_dm["pins"]["app"] == "prod_updated_sha"
    overview_pg = next(p for p in saved_dm["pages"] if p["source"] == OVERVIEW_PAGE)
    piece_ids = [p["id"] for p in overview_pg["pieces"]]
    assert len(piece_ids) == len(set(piece_ids)), piece_ids

    # retire_fact_code marks prose_ref claim with 0 remaining codes as UNBOUND
    reg_ret = load_register(ws.facts_dir, PRODUCT)
    reg_ret.claims["CLM-PROSE"] = Claim(
        claim_id="CLM-PROSE",
        page=OVERVIEW_PAGE,
        line=50,
        end_line=50,
        state=ClaimState.FRESH,
        text="Prose-backed claim.",
        codes=("PROD-PY-F-0001",),
        prose_ref="spec#1",
    )
    _, unbound = retire_fact_code(reg_ret, "PROD-PY-F-0001", reason="Removed.", retired_at="2026-12-03")
    assert "CLM-PROSE" in unbound
    assert reg_ret.claims["CLM-PROSE"].state == ClaimState.UNBOUND
