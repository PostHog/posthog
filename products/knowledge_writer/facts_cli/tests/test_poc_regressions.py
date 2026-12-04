"""Parser, model, lazy loading, atomic save order, and pure-Python BM25 unit tests for `facts_cli`."""

from __future__ import annotations

import os
import json
from pathlib import Path

import pytest
from unittest.mock import patch

from products.knowledge_writer.facts_cli.codes import (
    load_register,
    mint_fact_code,
    retire_fact_code,
    save_register,
    validate_register_completeness,
)
from products.knowledge_writer.facts_cli.mdx import reconcile_human_mdx, split_mdx, strip_mdx_markup
from products.knowledge_writer.facts_cli.schema import Claim, ClaimState, FactState, PinDeltaKind
from products.knowledge_writer.facts_cli.search import compute_impact, extract_query_tokens, search_facts
from products.knowledge_writer.facts_cli.slicing import (
    classify_pin,
    index_source_symbols,
    is_excluded_source_path,
    slice_symbol,
)

from .conftest import given_workspace


def test_mdx_steps_wrapper_preserves_fenced_code_blocks() -> None:
    mdx = (
        '---\ntitle: Install client\n---\n\n<Steps>\n<Step title="Install">\n\n'
        "Install the package before initializing the client wrapper.\n\n"
        "```bash\npip install acme-sdk\n```\n\n"
        "Configure the client with your project token:\n\n"
        "```python\nfrom acme import Client\nclient = Client()\n```\n\n"
        "</Step>\n</Steps>\n"
    )
    pieces = split_mdx("contents/docs/sample-product/install.mdx", mdx)
    assert [p.kind for p in pieces].count("code") == 2
    assert [p.kind for p in pieces].count("paragraph") == 2
    wrappers = [p for p in pieces if p.kind == "jsx"]
    assert len(wrappers) == 4
    assert all(p.pre_state == ClaimState.STRUCTURAL and not p.mappable for p in wrappers)


def test_strip_mdx_markup_preserves_inline_code_generics_and_balanced_multiline_jsx() -> None:
    stripped = strip_mdx_markup(
        "Method returns `Promise<User>` and `Map<string, Array<number>>` inside <Badge>beta</Badge>."
    )
    assert "Promise<User>" in stripped
    assert "Map<string, Array<number>>" in stripped
    assert "<Badge>" not in stripped and "beta" in stripped

    body_lines = "\n".join(f"Line {idx} inside long callout block." for idx in range(1, 20))
    long_jsx_mdx = f'---\ntitle: Callouts\n---\n\n<Callout icon="info">\n{body_lines}\n</Callout>\n\nTrailing prose.\n'
    pieces = split_mdx("contents/docs/sample-product/callouts.mdx", long_jsx_mdx)
    jsx_pieces = [p for p in pieces if p.kind == "jsx"]
    assert len(jsx_pieces) == 1
    assert jsx_pieces[0].start_line == 5 and jsx_pieces[0].end_line == 25
    assert pieces[-1].kind == "paragraph" and "Trailing prose." in pieces[-1].text


def test_cross_facts_seam_impact_resolves_adjacent_products(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(
        ws.facts_dir, "sample-product", include_codes=False, include_claims=True, include_seams=True
    )
    impact = compute_impact(register, ["PROD-API-F-0002", "PROD-PY-F-0001"])
    assert [p.page for p in impact.pages] == ["contents/docs/sample-product/overview.mdx"]
    assert {(s.product, s.code) for s in impact.seams} == {
        ("billing", "BIL-API-F-0001"),
        ("alerts", "ALT-UI-F-0001"),
    }


def test_fnmatch_excluded_globs_from_tool_yml_only() -> None:
    globs = ("**/tests/**", "**/__tests__/**", "*.test.tsx", "**/migrations/**")
    for excluded in (
        "products/sample_product/backend/tests/test_sync.py",
        "products/sample_product/frontend/__tests__/View.test.tsx",
        "products/sample_product/frontend/Widget.test.tsx",
        "products/sample_product/backend/migrations/0002_idx.py",
    ):
        assert is_excluded_source_path("app", excluded, globs) is True

    for non_excluded in (
        "products/sample_product/backend/services/calculator.py",
        "products/sample_product/backend/temporal/worker_io.py",
        "products/sample_product/backend/admin/sync_admin.py",
        "products/sample_product/backend/models/raw_sync_sql.py",
    ):
        assert is_excluded_source_path("app", non_excluded, globs) is False
        assert is_excluded_source_path("app", non_excluded, ()) is False


def test_statement_scanner_handles_urls_comments_backticks_and_rust_lifetimes() -> None:
    rust_src = (
        "pub fn parse_endpoint<'a>(input: &'a str) -> &'a str {\n"
        '    let default_url = "https://example.com/path}with{braces//not-a-comment";\n'
        "    /* block comment with unmatched } and ; */\n"
        "    if input.is_empty() {\n"
        "        return default_url;\n"
        "    }\n"
        "    input\n"
        "}\n"
        "pub fn trailing_fn() -> usize {\n"
        "    1\n"
        "}\n"
    )
    sliced_rs = slice_symbol("app", "src/ingest/parser.rs", rust_src, "parse_endpoint")
    assert sliced_rs is not None
    assert sliced_rs.start_line == 1 and sliced_rs.end_line == 8
    assert "input\n}" in sliced_rs.text

    ts_src = (
        "export function buildTemplate(tag: string): string {\n"
        "    const tpl = `prefix ${tag} literal } brace`;\n"
        "    return tpl;\n"
        "}\n"
    )
    sliced_ts = slice_symbol("app", "src/ui/tpl.ts", ts_src, "buildTemplate")
    assert sliced_ts is not None
    assert sliced_ts.start_line == 1 and sliced_ts.end_line == 4


def test_python_syntax_error_returns_empty_and_yaml_compose_slices_scalars() -> None:
    broken_py = "def broken(:\n    value = {'a': 1}\n    return value\n"
    assert index_source_symbols("app", "src/broken.py", broken_py) == ()

    yaml_text = (
        '"service.endpoint:v1": |\n'
        "  https://api.example.com/v1\n"
        "  timeout: 30s\n"
        "\n"
        "limits:\n"
        "  max_batch_bytes: 5000000\n"
    )
    quoted_slice = slice_symbol("app", "config/routes.yml", yaml_text, "service.endpoint:v1")
    assert quoted_slice is not None
    assert quoted_slice.start_line == 1 and quoted_slice.end_line == 3
    assert "timeout: 30s" in quoted_slice.text

    nested_slice = slice_symbol("app", "config/routes.yml", yaml_text, "limits.max_batch_bytes")
    assert nested_slice is not None
    assert nested_slice.start_line == 6 and nested_slice.end_line == 6


def test_two_pass_human_mdx_reanchoring() -> None:
    page = "contents/docs/sample-product/overview.mdx"
    p1 = "The service validates `$batch_item` properties before ingestion."
    p2_old = "Batch requests support `$batch_payload` sizes up to 5 MB by default."
    p2_new = "Batch requests support `$batch_payload` sizes up to 8 MB on the ingestion endpoint."
    p3 = "Groups batch items by `$session_key` during query execution."
    prev = (
        Claim(
            claim_id="CLM-001",
            page=page,
            line=5,
            end_line=5,
            state=ClaimState.FRESH,
            text=p1,
            codes=("PROD-API-F-0001",),
        ),
        Claim(
            claim_id="CLM-002",
            page=page,
            line=7,
            end_line=7,
            state=ClaimState.FRESH,
            text=p2_old,
            codes=("PROD-API-F-0002",),
        ),
        Claim(
            claim_id="CLM-003",
            page=page,
            line=9,
            end_line=9,
            state=ClaimState.FRESH,
            text=p3,
            codes=("PROD-API-F-0003",),
        ),
    )
    edited = f"---\ntitle: Sample\n---\n\n{p1}\n\n## Sizing\n\n{p2_new}\n\n{p3}\n"
    rec = reconcile_human_mdx(prev, split_mdx(page, edited), docs_commit="docs0002")
    by_id = {c.claim_id: c for c in rec.reconciled_claims}
    assert rec.exact_same_page == 2 and rec.human_edited == 1
    assert by_id["CLM-001"].state == ClaimState.FRESH
    assert by_id["CLM-002"].state == ClaimState.UNVERIFIED_HUMAN and "8 MB" in by_id["CLM-002"].text
    assert by_id["CLM-003"].line == 11


def test_monotonic_minting_and_completeness_after_retirement(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product")
    assert mint_fact_code(register, "api") == "PROD-API-F-0011"
    assert validate_register_completeness(register, docs_dir=ws.docs_dir).ok is True

    tomb, unbound = retire_fact_code(register, "PROD-PY-F-0001", reason="Removed syncs", retired_at="2028-02-01")
    assert tomb.code == "PROD-PY-F-0001" and unbound == ("CLM-003",)
    assert validate_register_completeness(register, docs_dir=ws.docs_dir).ok is True


def test_pin_classification_same_recheck_stale_and_relocated(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, "sample-product")
    pin = reg.facts["PROD-API-F-0001"].pins[0]
    orig = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")

    assert classify_pin(pin, head_commit="c2", file_text="// header\n" + orig).kind == PinDeltaKind.SAME
    recheck_src = orig.replace("!payload.is_empty()", "payload.len() >= 2")
    assert classify_pin(pin, head_commit="c3", file_text=recheck_src).kind == PinDeltaKind.RECHECK
    stale_src = orig.replace('"$batch_item"', '"$other_item"')
    assert classify_pin(pin, head_commit="c4", file_text=stale_src).kind == PinDeltaKind.STALE
    reloc = classify_pin(pin, head_commit="c5", file_text=None, repo_files={"src/ingest/v2.rs": orig})
    assert reloc.kind == PinDeltaKind.RELOCATED and reloc.updated_pin is not None
    assert reloc.updated_pin.path == "src/ingest/v2.rs"


def test_bm25_search_and_query_tokens_with_zero_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, "sample-product")
    sliced = slice_symbol(
        "app",
        "src/queries/session_runner.py",
        (ws.source_dir / "src/queries/session_runner.py").read_text(encoding="utf-8"),
        "SessionQueryRunner",
    )
    assert sliced is not None and "$session_key" in sliced.text

    exact_ids, _ = extract_query_tokens("See [docs](/docs/sample-product/overview) for `12,000,000` on `/v1/batch`.")
    assert "12000000" in exact_ids and "/v1/batch" in exact_ids
    assert not any("/docs/" in tok for tok in exact_ids)

    hits = search_facts(reg, "`$session_key` SessionQueryRunner", surfaces=("api",), states=(FactState.FRESH,), limit=5)
    assert hits[0].code == "PROD-API-F-0003"
    assert capsys.readouterr().err == ""


def test_lazy_query_and_impact_skip_unneeded_register_files(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    # Poison codes.yml, docsmap.json, outline/*.yml, and adjacent seam shards; `query` must only read sample-product/*.jsonl.
    (ws.facts_dir / "data" / "sample-product.codes.yml").write_text(":::invalid-yaml\n", encoding="utf-8")
    (ws.facts_dir / "data" / "sample-product.docsmap.json").write_text("{broken-json", encoding="utf-8")
    (ws.facts_dir / "outline" / "sample-product" / "ch-01-overview.yml").write_text(":::invalid\n", encoding="utf-8")
    (ws.facts_dir / "facts" / "billing" / "api.jsonl").write_text("{broken-jsonl\n", encoding="utf-8")

    q_out = ws.run_json("query 'MAX_BATCH_BYTES'")
    assert q_out["matches"][0]["code"] == "PROD-API-F-0002"

    # Restore docsmap, outline, and cross-product shards; keep slow codes.yml poisoned for `impact`.
    ws2 = given_workspace(tmp_path / "impact-ws")
    (ws2.facts_dir / "public-tools.yml").write_text(
        "tools:\n  - slug: billing\n    code: BIL\n  - slug: alerts\n    code: ALT\n", encoding="utf-8"
    )
    (ws2.facts_dir / "data" / "sample-product.codes.yml").write_text(":::invalid-yaml\n", encoding="utf-8")

    imp = ws2.run_json("impact PROD-API-F-0002")
    assert imp["pages"][0]["claims"][0]["claimId"] == "CLM-002"
    assert [s["code"] for s in imp["seams"]] == ["BIL-API-F-0001"]

    # When docsmap uses `#` section refs, `impact` lazily loads outline/*.yml to resolve them.
    ws3 = given_workspace(tmp_path / "section-ref-ws")
    (ws3.facts_dir / "outline" / "sample-product" / "ch-01-overview.yml").write_text(
        "key: ch-01-overview\nsections:\n  - key: sec-limits\n    refs:\n      - code: PROD-API-F-0002\n",
        encoding="utf-8",
    )
    dm_path = ws3.facts_dir / "data" / "sample-product.docsmap.json"
    dm = json.loads(dm_path.read_text(encoding="utf-8"))
    dm["pages"][0]["pieces"][3]["facts"] = ["sec-limits#1"]
    dm_path.write_text(json.dumps(dm) + "\n", encoding="utf-8")
    imp_ref = ws3.run_json("impact PROD-API-F-0002")
    assert imp_ref["pages"][0]["claims"][0]["claimId"] == "CLM-002"


def test_save_register_writes_repos_yml_last_atomically(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    register = load_register(ws.facts_dir, "sample-product")
    register.code_referenced_hash = "settled999"

    replaced_targets: list[tuple[str, str]] = []
    real_replace = os.replace

    def record_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replaced_targets.append((Path(src).name, Path(dst).name))
        real_replace(src, dst)

    with patch("os.replace", side_effect=record_replace):
        save_register(ws.facts_dir, register)

    dst_names = [dst for _, dst in replaced_targets]
    assert all(src.startswith(".") and src.endswith(".tmp") for src, _ in replaced_targets)
    assert "sample-product.codes.yml" in dst_names
    assert "api.jsonl" in dst_names
    assert "sample-product.docsmap.json" in dst_names
    assert dst_names[-1] == "repos.yml"
