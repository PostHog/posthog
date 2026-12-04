from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from products.knowledge_writer.facts_cli.codes import (
    append_recorded_exceptions,
    load_recorded_exceptions,
    load_register,
    mint_fact_code,
    save_closed_run_only,
)
from products.knowledge_writer.facts_cli.mdx import (
    diff_docs_against_base,
    find_piece_at_line,
    has_substantive_text_change,
    is_page_under_docs_roots,
    split_mdx,
)
from products.knowledge_writer.facts_cli.rules import format_refusal, refusal_token
from products.knowledge_writer.facts_cli.schema import (
    CallerRole,
    Claim,
    ClaimState,
    FactPort,
    FactState,
    FactsValidationError,
    FactsWorkspace,
    Pin,
    RecordedException,
    SettledRunRecord,
    SettleOutcome,
    StagedException,
)
from products.knowledge_writer.facts_cli.slicing import slice_symbol
from products.knowledge_writer.facts_cli.staged import (
    StagedClaimBinding,
    StagedClaimRemoval,
    StagedFactEdit,
    StagedFactProposal,
    StagedFactRetirement,
    StagedFactsChange,
    VerifiedQuoteEntry,
    collect_git_staged_files,
    dump_staged_change,
    load_staged_change,
)
from products.knowledge_writer.facts_cli.validate import (
    ValidationMode,
    plan_settle_merged,
    raise_if_invalid,
    validate_caller_role,
    validate_staged_form,
)
from products.knowledge_writer.facts_cli.validate_facts import parse_port_flag, validate_port_spec

from .conftest import (
    EXPORTS_PATH,
    EXPORTS_PY,
    EXPORTS_QUOTE,
    EXPORTS_SYMBOL,
    HAS_ITEMS_RS,
    OVERVIEW_PAGE,
    PRODUCT,
    REPEATED_LINE,
    SampleWorkspace,
    add_source_file,
    append_docs,
    append_to_source_file,
    given_workspace,
    register_snapshot,
    replace_docs_text,
    write_patch,
)


def _ws_obj(ws: SampleWorkspace, *, with_source: bool = True) -> FactsWorkspace:
    return FactsWorkspace(
        facts_dir=ws.facts_dir,
        docs_dir=ws.docs_dir,
        source_dirs={"app": ws.source_dir} if with_source else {},
    )


def _make_pin(ws: SampleWorkspace, path: str, symbol: str, quote: str) -> Pin:
    text = (ws.source_dir / path).read_text(encoding="utf-8")
    sl = slice_symbol("app", path, text, symbol)
    assert sl is not None
    return Pin(
        repo="app",
        path=path,
        symbol=symbol,
        commit="head0001",
        md5=sl.md5,
        quote=quote,
        start_line=sl.start_line,
        end_line=sl.end_line,
    )


def _base_form(**kwargs: object) -> StagedFactsChange:
    defaults: dict[str, object] = {"version": 1, "product": PRODUCT, "run_id": "run-test-1"}
    defaults.update(kwargs)
    return StagedFactsChange(**defaults)  # type: ignore[arg-type]


def test_rules_tokens_and_formatting() -> None:
    assert refusal_token("quote-in-symbol") == "must:quote-in-symbol"
    assert refusal_token("no-fact") == "should:no-fact"
    must_msg = format_refusal("quote-in-symbol", "bad quote")
    assert must_msg.startswith("must:quote-in-symbol [bad quote]:")
    should_msg = format_refusal("no-fact")
    assert should_msg.startswith("should:no-fact:") and "[" not in should_msg


def test_staged_zero_trust_roundtrip_and_git_file_collection(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    change = StagedFactsChange(
        version=1,
        product=PRODUCT,
        run_id="run-rt",
        proposed=(
            StagedFactProposal(
                code="NEW-1",
                surface="api",
                summary="s",
                pins=(Pin(repo="app", path="a.py", symbol="f", commit="c", md5="m", quote="   "),),
                ports=(FactPort(kind="bad", direction="wrong", key=" "),),
            ),
        ),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-NEW-1",
                page=OVERVIEW_PAGE,
                line=0,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text="txt",
                why="   ",
                structural=True,
            ),
        ),
        removed_claims=(StagedClaimRemoval(claim_id="CLM-001", why="   "),),
        exceptions=(StagedException(rule="no-fact", target="CLM-NEW-1", why="  "),),
        verified_quotes=(VerifiedQuoteEntry(code="NEW-1", repo="app", path="a.py", quote="   "),),
    )
    out_file = tmp_path / "staged.json"
    dump_staged_change(change, out_file)
    reloaded = load_staged_change(out_file)
    assert reloaded.proposed[0].pins[0].quote == "   "
    assert reloaded.proposed[0].ports[0] == FactPort(kind="bad", direction="wrong", key=" ")
    assert reloaded.bindings[0].line == 0 and reloaded.bindings[0].why == "   "
    assert reloaded.removed_claims[0].why == "   "
    assert reloaded.exceptions[0].why == "  "

    repo_root = ws.facts_dir.parent
    git_cfg = [
        "git",
        "-C",
        str(repo_root),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run([*git_cfg, "init", "-q"], check=True)
    subprocess.run([*git_cfg, "add", "-A"], check=True)
    subprocess.run([*git_cfg, "commit", "-q", "-m", "init"], check=True)
    (ws.facts_dir / "facts" / PRODUCT / "ui.jsonl").write_text("{}\n", encoding="utf-8")
    head_sha, patches = collect_git_staged_files(repo_root, PRODUCT)
    assert head_sha and any(p.path.endswith("ui.jsonl") and p.status == "added" for p in patches)


def test_mdx_helpers_and_docs_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    roots = ("contents/docs/sample-product",)
    assert is_page_under_docs_roots("contents/docs/sample-product/overview.mdx", roots)
    assert not is_page_under_docs_roots("contents/docs/sample-product-evil/p.mdx", roots)
    assert not has_substantive_text_change("Uses `$batch_item` now.", "Uses $batch_item now")
    assert has_substantive_text_change("Supports 5 MB payloads.", "Supports 10 MB payloads.")

    pieces = split_mdx(OVERVIEW_PAGE, (ws.docs_dir / OVERVIEW_PAGE).read_text(encoding="utf-8"))
    hit = find_piece_at_line(pieces, 7)
    assert hit is not None and "$batch_item" in hit.text

    with pytest.raises(FactsValidationError, match="docs-base-present"):
        diff_docs_against_base(ws.docs_dir, "deadbeef" * 5, roots)

    replace_docs_text(ws, "5 MB", "10 MB", page=OVERVIEW_PAGE)
    new_page = ws.docs_dir / "contents/docs/sample-product/new-page.mdx"
    new_page.write_text("---\ntitle: New\n---\n\nFreshly written line.\n", encoding="utf-8")
    diff = diff_docs_against_base(ws.docs_dir, ws.env["FACTS_DOCS_BASE"], roots)
    assert OVERVIEW_PAGE in diff.pages
    assert any("10 MB" in p.text for p in diff.pages[OVERVIEW_PAGE].changed_or_new_pieces)
    assert "contents/docs/sample-product/new-page.mdx" in diff.pages


def test_codes_recorded_exceptions_closed_run_only_and_monotonic_mint(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    assert mint_fact_code(reg, "api") == "PROD-API-F-0011"
    rec = RecordedException(
        run_id="r1", pr=42, rule="no-fact", target="CLM-9", why="High-level summary.", date="2026-01-01"
    )
    append_recorded_exceptions(reg, (rec,))
    assert load_recorded_exceptions(reg.codes_meta) == (rec,)

    before = register_snapshot(ws)
    save_closed_run_only(
        ws.facts_dir,
        PRODUCT,
        SettledRunRecord(run_id="run-closed", pr=99, outcome=SettleOutcome.CLOSED, settled_at="2026-01-01"),
    )
    after = register_snapshot(ws)
    assert {k: v for k, v in before.items() if not k.endswith(".codes.yml")} == {
        k: v for k, v in after.items() if not k.endswith(".codes.yml")
    }
    reloaded = load_register(ws.facts_dir, PRODUCT)
    assert reloaded.settled_runs["run-closed"].outcome == SettleOutcome.CLOSED


def test_role_and_port_validation_rules() -> None:
    with pytest.raises(FactsValidationError, match="must:role-required"):
        validate_caller_role(None, "propose")
    validate_caller_role(None, "query")
    with pytest.raises(FactsValidationError, match="must:role-not-permitted"):
        validate_caller_role(CallerRole.SERVER, "propose")
    with pytest.raises(FactsValidationError, match="must:role-not-permitted"):
        validate_caller_role(CallerRole.WRITER, "settle")
    validate_caller_role(CallerRole.WRITER, "propose")
    validate_caller_role(CallerRole.JUDGE, "check")
    validate_caller_role(CallerRole.SERVER, "verify")
    validate_caller_role(CallerRole.SERVER, "settle")

    port = parse_port_flag("event:emit:sync_done")
    assert port == FactPort(kind="event", direction="emit", key="sync_done")
    assert validate_port_spec(port)
    with pytest.raises(FactsValidationError, match="must:port-format"):
        parse_port_flag("bad")
    assert not validate_port_spec(FactPort(kind="bad:kind", direction="emit", key="k"))
    assert not validate_port_spec(FactPort(kind="  ", direction="emit", key="k"))
    assert not validate_port_spec(FactPort(kind="event", direction="unknown", key="k"))
    assert not validate_port_spec(FactPort(kind="event", direction="emit", key=" "))


def test_validate_environment_and_fact_write_rules(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    res_env = validate_staged_form(
        _ws_obj(ws, with_source=False),
        reg,
        _base_form(
            retired=(StagedFactRetirement(code="PROD-API-F-0001", prev_state=FactState.GONE, reason="Removed."),)
        ),
        mode=ValidationMode.VERIFY,
        diff_path=None,
        docs_base=None,
    )
    assert {"docs-base-present", "source-present"} <= {v.rule_id for v in res_env.violations}

    exp_patch = add_source_file(ws, EXPORTS_PATH, EXPORTS_PY)
    exp_pin = _make_pin(ws, EXPORTS_PATH, EXPORTS_SYMBOL, EXPORTS_QUOTE)

    res_no_diff = validate_staged_form(
        _ws_obj(ws),
        reg,
        _base_form(proposed=(StagedFactProposal(code="NEW-1", surface="py", summary="Exports", pins=(exp_pin,)),)),
        mode=ValidationMode.VERIFY,
        diff_path=None,
        docs_base=docs_base,
    )
    assert "diff-required" in {v.rule_id for v in res_no_diff.violations}

    # Append HAS_ITEMS_RS to validator.rs: same body line text as validate_batch, but only in the new fn
    val_patch = append_to_source_file(ws, "src/ingest/validator.rs", HAS_ITEMS_RS)
    old_fn_pin = _make_pin(ws, "src/ingest/validator.rs", "validate_batch", REPEATED_LINE.strip())
    existing_pin = reg.facts["PROD-API-F-0001"].pins[0]
    bad_quote_pin = replace(exp_pin, quote="not in symbol")

    stale_f1 = replace(reg.facts["PROD-API-F-0001"], state=FactState.STALE)
    stale_f3 = replace(reg.facts["PROD-API-F-0003"], state=FactState.STALE)
    gone_f4 = replace(reg.facts["PROD-PY-F-0001"], state=FactState.GONE)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    reg_mut = replace(
        reg,
        facts={**reg.facts, "PROD-API-F-0001": stale_f1, "PROD-API-F-0003": stale_f3, "PROD-PY-F-0001": gone_f4},
    )

    form = _base_form(
        proposed=(
            StagedFactProposal(
                code="NEW-1",
                surface="py",
                summary="Bad quote and port",
                pins=(bad_quote_pin,),
                ports=(FactPort(kind="bad:kind", direction="unknown", key=" "),),
            ),
            StagedFactProposal(code="NEW-2", surface="api", summary="Not new", pins=(old_fn_pin,)),
            StagedFactProposal(code="NEW-3", surface="api", summary="Dup live", pins=(existing_pin,)),
        ),
        updating=(
            StagedFactEdit(
                code="PROD-API-F-0002",
                prev_state=FactState.FRESH,
                prev_summary=reg.facts["PROD-API-F-0002"].summary,
                prev_pins=reg.facts["PROD-API-F-0002"].pins,
                summary="Edited while fresh",
                pins=reg.facts["PROD-API-F-0002"].pins,
            ),
            StagedFactEdit(
                code="PROD-API-F-0003",
                prev_state=FactState.STALE,
                prev_summary=stale_f3.summary,
                prev_pins=stale_f3.pins,
                summary="Moved to another symbol",
                pins=(exp_pin,),
            ),
        ),
        retired=(
            StagedFactRetirement(code="PROD-API-F-0002", prev_state=FactState.FRESH, reason="   "),
            StagedFactRetirement(code="PROD-PY-F-0001", prev_state=FactState.GONE, reason="Removed legacy sync."),
        ),
    )
    diff_file = write_patch(ws, "all.patch", exp_patch, val_patch)
    res = validate_staged_form(
        _ws_obj(ws),
        reg_mut,
        form,
        mode=ValidationMode.VERIFY,
        diff_path=diff_file,
        docs_base=docs_base,
    )
    rules = {v.rule_id for v in res.violations}
    assert {
        "quote-in-symbol",
        "port-format",
        "not-new",
        "duplicate",
        "not-invalidated",
        "moves-fact",
        "still-supported",
        "reason-required",
        "unhandled-fact",
        "claim-stranded",
    } <= rules
    with pytest.raises(FactsValidationError, match="must:quote-in-symbol"):
        raise_if_invalid(res)


def test_validate_docs_binding_removals_should_and_exceptions(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    line_new = append_docs(ws, "Newly added prose sentence.", page=OVERVIEW_PAGE)
    replace_docs_text(ws, "5 MB", "10 MB", page=OVERVIEW_PAGE)
    outside_rel = "contents/docs/other-product/guide.mdx"
    outside_file = ws.docs_dir / outside_rel
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_file.write_text("Unattributed outside line.\n", encoding="utf-8")

    stale_f3 = replace(reg.facts["PROD-API-F-0003"], state=FactState.STALE)
    stale_c1 = replace(reg.claims["CLM-001"], state=ClaimState.STALE)
    contradicted_c3 = replace(reg.claims["CLM-003"], state=ClaimState.CONTRADICTED)
    reg_mut = replace(
        reg,
        facts={**reg.facts, "PROD-API-F-0003": stale_f3},
        claims={**reg.claims, "CLM-001": stale_c1, "CLM-003": contradicted_c3},
    )

    form = _base_form(
        updating=(
            StagedFactEdit(
                code="PROD-PY-F-0001",
                prev_state=FactState.FRESH,
                prev_summary=reg.facts["PROD-PY-F-0001"].summary,
                prev_pins=reg.facts["PROD-PY-F-0001"].pins,
                summary="Trigger in-scope contradicted CLM-003.",
                pins=reg.facts["PROD-PY-F-0001"].pins,
            ),
        ),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-001",
                page=OVERVIEW_PAGE,
                line=7,
                prev_state=ClaimState.STALE,
                prev_codes=("PROD-API-F-0001",),
                codes=("PROD-API-F-0001",),
                text="The service validates `$batch_item` properties before ingestion.",
                existed_before_run=True,
                why="Still matches.",
            ),
            StagedClaimBinding(
                claim_id="CLM-002",
                page=OVERVIEW_PAGE,
                line=9,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-API-F-0002",),
                codes=("PROD-API-F-9999", "PROD-API-F-0003"),
                text="Batch requests support payloads up to 10 MB by default.",
                existed_before_run=True,
                why="Updated limit.",
            ),
            StagedClaimBinding(
                claim_id="CLM-004",
                page=OVERVIEW_PAGE,
                line=13,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-API-F-0003",),
                codes=(),
                text="Groups batch items by `$session_key` during query execution.",
                existed_before_run=True,
                structural=True,
                why="Treat as framing.",
            ),
            StagedClaimBinding(
                claim_id="CLM-001",
                page=OVERVIEW_PAGE,
                line=11,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-API-F-0001",),
                codes=("PROD-API-F-0001",),
                text="Wrong text for line",
                existed_before_run=True,
                why="Moved wrong.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-1",
                page=OVERVIEW_PAGE,
                line=13,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0003",),
                text="Groups batch items by `$session_key` during query execution.",
                existed_before_run=False,
                why="Overlaps CLM-004.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-3",
                page=OVERVIEW_PAGE,
                line=999,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text="Missing line",
                existed_before_run=False,
                why="Bad line.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-4",
                page=outside_rel,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text="Unattributed outside line.",
                existed_before_run=False,
                why="Outside.",
                rule="no-fact",
            ),
        ),
        removed_claims=(
            StagedClaimRemoval(claim_id="CLM-001", why="Still on page"),
            StagedClaimRemoval(claim_id="CLM-999", why="Unknown claim"),
        ),
        exceptions=(
            StagedException(rule="unknown-fact", target="CLM-002", why="Cannot waive MUST"),
            StagedException(rule="no-fact", target="CLM-001", why="Unused waiver"),
            StagedException(rule="structural-over-facts", target="CLM-004", why="   "),
        ),
    )
    res = validate_staged_form(
        _ws_obj(ws),
        reg_mut,
        form,
        mode=ValidationMode.VERIFY,
        diff_path=None,
        docs_base=docs_base,
    )
    rules = {v.rule_id for v in res.violations}
    assert {
        "claim-unchanged",
        "unknown-fact",
        "unreconciled-fact",
        "claim-not-moved",
        "binding-text-on-page",
        "new-on-existing-text",
        "structural-over-facts",
        "reason-required",
        "line-on-page",
        "claim-unresolved",
        "outside-roots",
        "no-fact",
        "removal-text-gone",
        "unknown-claim",
        "cannot-waive",
        "unused-exception",
        "unattributed-text",
    } <= rules
    assert any(v.rule_id == "unattributed-text" and f"{OVERVIEW_PAGE}:{line_new}" in v.target for v in res.violations)

    res_unattr = validate_staged_form(
        _ws_obj(ws),
        reg,
        _base_form(),
        mode=ValidationMode.VERIFY,
        diff_path=None,
        docs_base=docs_base,
    )
    assert any(v.rule_id == "unattributed-text" and outside_rel in v.target for v in res_unattr.violations)


def test_plan_settle_merged_partial_skips_cascade_remaps_and_anchoring(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    exp_patch = add_source_file(ws, EXPORTS_PATH, EXPORTS_PY)
    exp_pin = _make_pin(ws, EXPORTS_PATH, EXPORTS_SYMBOL, EXPORTS_QUOTE)
    bad_pin = replace(exp_pin, quote="does not exist")
    reg = load_register(ws.facts_dir, PRODUCT)

    orig_text = (ws.docs_dir / OVERVIEW_PAGE).read_text(encoding="utf-8")
    shifted = orig_text.replace("## Events and limits", "\n## Events and limits")
    shifted += "\nExports rows to CSV.\n\nBad export claim.\n\nReviewer rewrote this sentence.\n"
    (ws.docs_dir / OVERVIEW_PAGE).write_text(shifted, encoding="utf-8")
    merged_pieces = split_mdx(OVERVIEW_PAGE, shifted)
    human_line = merged_pieces[-1].start_line

    form = _base_form(
        proposed=(
            StagedFactProposal(code="NEW-1", surface="py", summary="Exports CSV.", pins=(exp_pin,)),
            StagedFactProposal(code="NEW-BAD", surface="py", summary="Bad quote.", pins=(bad_pin,)),
        ),
        updating=(
            StagedFactEdit(
                code="PROD-API-F-0002",
                prev_state=FactState.FRESH,
                prev_summary=reg.facts["PROD-API-F-0002"].summary,
                prev_pins=reg.facts["PROD-API-F-0002"].pins,
                summary="Edited while fresh.",
                pins=reg.facts["PROD-API-F-0002"].pins,
            ),
        ),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-NEW-1",
                page=OVERVIEW_PAGE,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("NEW-1",),
                text="Exports rows to CSV.",
                existed_before_run=False,
                why="Describes CSV export.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-2",
                page=OVERVIEW_PAGE,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("NEW-BAD",),
                text="Bad export claim.",
                existed_before_run=False,
                why="Cites skipped proposal.",
            ),
            StagedClaimBinding(
                claim_id="CLM-002",
                page=OVERVIEW_PAGE,
                line=9,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-API-F-0002",),
                codes=("PROD-API-F-0002",),
                text="Batch requests support payloads up to 5 MB by default.",
                existed_before_run=True,
                why="Cites concurrent edit.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-3",
                page=OVERVIEW_PAGE,
                line=human_line,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("NEW-1",),
                text="Original agent text before human edit.",
                existed_before_run=False,
                why="Human edited before merge.",
            ),
        ),
        exceptions=(StagedException(rule="no-fact", target="CLM-NONE", why="Stale waiver."),),
    )
    before_codes = set(reg.facts)
    before_claims = set(reg.claims)
    diff_file = write_patch(ws, "exp.patch", exp_patch)
    plan = plan_settle_merged(_ws_obj(ws), reg, form, diff_path=diff_file)
    assert set(reg.facts) == before_codes and set(reg.claims) == before_claims
    assert len(plan.applied_proposals) == 1
    assert {r.placeholder: r.code for r in plan.remapped_codes} == {"NEW-1": "PROD-PY-F-0002"}
    assert {r.placeholder: r.claim_id for r in plan.remapped_claims}["CLM-NEW-1"] == "CLM-005"

    skip_pairs = {(s.rule, s.target) for s in plan.skipped}
    assert ("must:quote-in-symbol", "NEW-BAD") in skip_pairs
    assert ("must:unreconciled-fact", "CLM-NEW-2") in skip_pairs
    assert ("must:not-invalidated", "PROD-API-F-0002") in skip_pairs
    assert ("must:unused-exception", "CLM-NONE") in skip_pairs

    by_id = {rb.assigned_claim_id: rb for rb in plan.applied_bindings}
    assert by_id["CLM-005"].target_state == ClaimState.FRESH
    assert by_id["CLM-005"].final_codes == ("PROD-PY-F-0002",)
    assert by_id["CLM-002"].target_state == ClaimState.STALE
    assert by_id["CLM-002"].merged_line == 10
    human_claim = next(rb for rb in plan.applied_bindings if rb.assigned_claim_id not in ("CLM-005", "CLM-002"))
    assert human_claim.target_state == ClaimState.UNVERIFIED_HUMAN

    with pytest.raises(FactsValidationError, match="must:source-present"):
        plan_settle_merged(_ws_obj(ws, with_source=False), reg, form, diff_path=diff_file)


def test_valid_should_waivers_and_settle_retirement_remap_and_stranding(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    outside_rel = "contents/docs/other-product/notes.mdx"
    outside_file = ws.docs_dir / outside_rel
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_file.write_text("General overview note.\n", encoding="utf-8")

    reg_waive = replace(
        reg,
        claims={**reg.claims, "CLM-001": replace(reg.claims["CLM-001"], state=ClaimState.STALE)},
    )
    form_waived = _base_form(
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-001",
                page=OVERVIEW_PAGE,
                line=7,
                prev_state=ClaimState.STALE,
                prev_codes=("PROD-API-F-0001",),
                codes=("PROD-API-F-0001",),
                text="The service validates `$batch_item` properties before ingestion.",
                existed_before_run=True,
                why="Re-confirmed unchanged claim.",
            ),
            StagedClaimBinding(
                claim_id="CLM-004",
                page=OVERVIEW_PAGE,
                line=13,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-API-F-0003",),
                codes=(),
                text="Groups batch items by `$session_key` during query execution.",
                existed_before_run=True,
                structural=True,
                why="Pure navigation framing.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-2",
                page=outside_rel,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text="General overview note.",
                existed_before_run=False,
                why="Outside concept.",
                rule="no-fact",
            ),
        ),
        exceptions=(
            StagedException(rule="claim-unchanged", target="CLM-001", why="Re-confirmed against code."),
            StagedException(rule="structural-over-facts", target="CLM-004", why="Pure navigation text."),
            StagedException(rule="outside-roots", target=outside_rel, why="Cross-cutting guide."),
            StagedException(rule="no-fact", target="CLM-NEW-2", why="High-level concept."),
        ),
    )
    res_waived = validate_staged_form(
        _ws_obj(ws),
        reg_waive,
        form_waived,
        mode=ValidationMode.VERIFY,
        diff_path=None,
        docs_base=docs_base,
    )
    assert res_waived.ok
    assert len(res_waived.granted_exceptions) == 4

    exp_patch = add_source_file(ws, EXPORTS_PATH, EXPORTS_PY)
    exp_pin = _make_pin(ws, EXPORTS_PATH, EXPORTS_SYMBOL, EXPORTS_QUOTE)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    (ws.source_dir / "src/ingest/limits.rs").unlink()
    reg_gone = replace(
        reg,
        facts={
            **reg.facts,
            "PROD-PY-F-0001": replace(reg.facts["PROD-PY-F-0001"], state=FactState.GONE),
            "PROD-API-F-0002": replace(reg.facts["PROD-API-F-0002"], state=FactState.GONE),
        },
    )
    form_retire = _base_form(
        proposed=(StagedFactProposal(code="NEW-1", surface="py", summary="Exports CSV.", pins=(exp_pin,)),),
        retired=(
            StagedFactRetirement(
                code="PROD-PY-F-0001", prev_state=FactState.GONE, reason="Replaced by CSV export.", replaced_by="NEW-1"
            ),
            StagedFactRetirement(code="PROD-API-F-0002", prev_state=FactState.GONE, reason="Removed limit."),
        ),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-003",
                page=OVERVIEW_PAGE,
                line=11,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-PY-F-0001",),
                codes=("NEW-1",),
                text="Configure legacy syncs from the Syncs endpoint.",
                existed_before_run=True,
                why="Re-bound after replacement.",
            ),
        ),
        exceptions=(StagedException(rule="claim-unchanged", target="CLM-003", why="Text still applies."),),
    )
    diff_file = write_patch(ws, "exp2.patch", exp_patch)
    plan = plan_settle_merged(_ws_obj(ws), reg_gone, form_retire, diff_path=diff_file)
    assert len(plan.applied_retirements) == 1
    assert plan.applied_retirements[0][0].code == "PROD-PY-F-0001"
    assert plan.applied_retirements[0][1] == "PROD-PY-F-0002"
    assert ("must:claim-stranded", "CLM-002") in {(s.rule, s.target) for s in plan.skipped}


def test_noncanonical_path_and_symlink_cannot_bypass_binding_checks(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    outside = ws.docs_dir / "contents/docs/other-product/notes.mdx"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("Symlinked secret note outside docs roots.\n", encoding="utf-8")
    link_rel = "contents/docs/sample-product/alias.mdx"
    os.symlink(outside, ws.docs_dir / link_rel)

    forged_form = _base_form(
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-FORGED-1",
                page=f"./{OVERVIEW_PAGE}",
                line=7,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0001",),
                text="The service validates `$batch_item` properties before ingestion.",
                existed_before_run=False,
                why="Bypass attempt with dot-slash.",
            ),
            StagedClaimBinding(
                claim_id="CLM-FORGED-2",
                page=link_rel,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0001",),
                text="Symlinked secret note outside docs roots.",
                existed_before_run=False,
                why="Bypass attempt via symlink.",
            ),
        )
    )
    res = validate_staged_form(_ws_obj(ws), reg, forged_form, mode=ValidationMode.VERIFY, docs_base=docs_base)
    assert not res.ok
    assert {(v.rule_id, v.target) for v in res.violations} >= {
        ("line-on-page", "CLM-FORGED-1"),
        ("line-on-page", "CLM-FORGED-2"),
    }
    plan = plan_settle_merged(_ws_obj(ws), reg, forged_form)
    assert len(plan.applied_bindings) == 0
    assert {(s.rule, s.target) for s in plan.skipped} >= {
        ("must:line-on-page", "CLM-FORGED-1"),
        ("must:line-on-page", "CLM-FORGED-2"),
    }


def test_single_binding_exception_waives_at_most_one_forged_binding(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    overview_file = ws.docs_dir / OVERVIEW_PAGE
    orig_text = overview_file.read_text(encoding="utf-8")
    p1 = "First unverified conceptual statement on the overview page."
    p2 = "Second forged conceptual statement reusing the same placeholder."
    overview_file.write_text(f"{orig_text}\n{p1}\n\n{p2}\n", encoding="utf-8")
    pieces = split_mdx(OVERVIEW_PAGE, overview_file.read_text(encoding="utf-8"))
    l1 = next(p.start_line for p in pieces if p.text == p1)
    l2 = next(p.start_line for p in pieces if p.text == p2)

    form = _base_form(
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-NEW-1",
                page=OVERVIEW_PAGE,
                line=l1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text=p1,
                existed_before_run=False,
                why="Legitimate unverified note.",
            ),
            StagedClaimBinding(
                claim_id="CLM-NEW-1",
                page=OVERVIEW_PAGE,
                line=l2,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=(),
                text=p2,
                existed_before_run=False,
                why="Second forged binding sharing placeholder.",
            ),
        ),
        exceptions=(StagedException(rule="no-fact", target="CLM-NEW-1", why="Only one note waived."),),
    )
    res = validate_staged_form(_ws_obj(ws), reg, form, mode=ValidationMode.VERIFY, docs_base=docs_base)
    assert not res.ok
    assert ("no-fact", "CLM-NEW-1") in {(v.rule_id, v.target) for v in res.violations}

    plan = plan_settle_merged(_ws_obj(ws), reg, form)
    assert len(plan.applied_bindings) == 1
    assert plan.applied_bindings[0].merged_text == p1
    assert ("should:no-fact", "CLM-NEW-1") in {(s.rule, s.target) for s in plan.skipped}

    outside_rel = "contents/docs/other-product/multi.mdx"
    outside_file = ws.docs_dir / outside_rel
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_file.write_text(f"{p1}\n\n{p2}\n", encoding="utf-8")
    page_form = _base_form(
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-OUT-A",
                page=outside_rel,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0001",),
                text=p1,
                existed_before_run=False,
                why="First binding on outside page.",
            ),
            StagedClaimBinding(
                claim_id="CLM-OUT-B",
                page=outside_rel,
                line=3,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0001",),
                text=p2,
                existed_before_run=False,
                why="Second binding on outside page.",
            ),
        ),
        exceptions=(StagedException(rule="outside-roots", target=outside_rel, why="Shared cross-cutting page."),),
    )
    page_plan = plan_settle_merged(_ws_obj(ws), reg, page_form)
    assert len(page_plan.applied_bindings) == 2
    assert not page_plan.skipped


def test_settle_enforces_outside_roots_and_grants_removal_only_exception(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)

    outside_rel = "contents/docs/other-product/notes.mdx"
    outside_file = ws.docs_dir / outside_rel
    outside_file.parent.mkdir(parents=True, exist_ok=True)
    outside_text = "Cross-product ingestion rate note outside docs roots."
    outside_file.write_text(f"{outside_text}\n", encoding="utf-8")

    unwaived = _base_form(
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-OUT-NEW",
                page=outside_rel,
                line=1,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0001",),
                text=outside_text,
                existed_before_run=False,
                why="Outside docs roots without waiver.",
            ),
        )
    )
    plan_unwaived = plan_settle_merged(_ws_obj(ws), reg, unwaived)
    assert len(plan_unwaived.applied_bindings) == 0
    assert ("should:outside-roots", outside_rel) in {(s.rule, s.target) for s in plan_unwaived.skipped}

    waived = replace(
        unwaived,
        exceptions=(StagedException(rule="outside-roots", target=outside_rel, why="Approved external guide."),),
    )
    plan_waived = plan_settle_merged(_ws_obj(ws), reg, waived)
    assert len(plan_waived.applied_bindings) == 1
    assert len(plan_waived.granted_exceptions) == 1
    assert not plan_waived.skipped

    reg_with_outside = replace(
        reg,
        claims={
            **reg.claims,
            "CLM-OUT-1": Claim(
                claim_id="CLM-OUT-1",
                page=outside_rel,
                line=1,
                state=ClaimState.FRESH,
                codes=("PROD-API-F-0001",),
                text=outside_text,
            ),
        },
    )
    outside_file.write_text("Replaced with unrelated content.\n", encoding="utf-8")
    removal_form = _base_form(
        removed_claims=(StagedClaimRemoval(claim_id="CLM-OUT-1", why="Removed outdated outside note."),),
        exceptions=(StagedException(rule="outside-roots", target=outside_rel, why="Cleaning up outside page."),),
    )
    plan_rem = plan_settle_merged(_ws_obj(ws), reg_with_outside, removal_form)
    assert len(plan_rem.applied_removals) == 1
    assert len(plan_rem.granted_exceptions) == 1
    assert not plan_rem.skipped


def test_duplicate_proposal_placeholder_preserves_pins_and_duplicate_edit_is_rejected(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)

    multi_src = 'def export_csv(rows):\n    return ",".join(rows)\n\n\ndef export_json(rows):\n    return "[" + ",".join(rows) + "]"\n'
    patch_text = add_source_file(ws, EXPORTS_PATH, multi_src)
    diff_file = write_patch(ws, "multi.patch", patch_text)
    pin_csv = _make_pin(ws, EXPORTS_PATH, "export_csv", 'return ",".join(rows)')
    pin_json = _make_pin(ws, EXPORTS_PATH, "export_json", 'return "[" + ",".join(rows) + "]"')

    dup_prop_form = _base_form(
        proposed=(
            StagedFactProposal(code="NEW-1", surface="py", summary="Exports rows as CSV.", pins=(pin_csv,)),
            StagedFactProposal(code="NEW-1", surface="py", summary="Exports rows as JSON.", pins=(pin_json,)),
        )
    )
    plan_props = plan_settle_merged(_ws_obj(ws), reg, dup_prop_form, diff_path=diff_file)
    assert len(plan_props.applied_proposals) == 2
    assert plan_props.applied_proposals[0][1] != plan_props.applied_proposals[1][1]
    assert plan_props.applied_proposals[0][2][0].symbol == "export_csv"
    assert plan_props.applied_proposals[1][2][0].symbol == "export_json"

    orig_f1 = reg.facts["PROD-API-F-0001"]
    reg_stale = replace(
        reg,
        facts={**reg.facts, "PROD-API-F-0001": replace(orig_f1, state=FactState.STALE)},
    )
    dup_edit_form = _base_form(
        updating=(
            StagedFactEdit(
                code="PROD-API-F-0001",
                prev_state=FactState.STALE,
                prev_summary=orig_f1.summary,
                prev_pins=orig_f1.pins,
                summary="Updated validation summary.",
                pins=orig_f1.pins,
            ),
            StagedFactEdit(
                code="PROD-API-F-0001",
                prev_state=FactState.STALE,
                prev_summary=orig_f1.summary,
                prev_pins=orig_f1.pins,
                summary="Second conflicting edit for same code.",
                pins=orig_f1.pins,
            ),
        )
    )
    res_edit = validate_staged_form(
        _ws_obj(ws),
        reg_stale,
        dup_edit_form,
        mode=ValidationMode.VERIFY,
        diff_path=diff_file,
        docs_base=ws.env["FACTS_DOCS_BASE"],
    )
    assert not res_edit.ok
    assert ("duplicate", "PROD-API-F-0001") in {(v.rule_id, v.target) for v in res_edit.violations}

    plan_edit = plan_settle_merged(_ws_obj(ws), reg_stale, dup_edit_form, diff_path=diff_file)
    assert len(plan_edit.applied_edits) == 1
    assert plan_edit.applied_edits[0][0].summary == "Updated validation summary."
    assert ("must:duplicate", "PROD-API-F-0001") in {(s.rule, s.target) for s in plan_edit.skipped}


def test_still_supported_and_moves_fact_fail_closed_on_unreadable_oversized_and_syntax_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    exp_patch = add_source_file(ws, EXPORTS_PATH, EXPORTS_PY)
    exp_pin = _make_pin(ws, EXPORTS_PATH, EXPORTS_SYMBOL, EXPORTS_QUOTE)
    diff_file = write_patch(ws, "exp.patch", exp_patch)

    legacy_file = ws.source_dir / "products/sample_product/backend/legacy_sync.py"
    reg_stale = replace(
        reg,
        facts={**reg.facts, "PROD-PY-F-0001": replace(reg.facts["PROD-PY-F-0001"], state=FactState.STALE)},
    )
    retire_form = _base_form(
        retired=(StagedFactRetirement(code="PROD-PY-F-0001", prev_state=FactState.GONE, reason="Removed."),)
    )
    move_form = _base_form(
        updating=(
            StagedFactEdit(
                code="PROD-PY-F-0001",
                prev_state=FactState.STALE,
                prev_summary=reg.facts["PROD-PY-F-0001"].summary,
                prev_pins=reg.facts["PROD-PY-F-0001"].pins,
                summary="Try moving onto another symbol.",
                pins=(exp_pin,),
            ),
        )
    )

    # 1. Oversized file (> MAX_SOURCE_FILE_BYTES)
    monkeypatch.setattr("products.knowledge_writer.facts_cli.limits.MAX_SOURCE_FILE_BYTES", 10)
    res_big_ret = validate_staged_form(
        _ws_obj(ws), reg_stale, retire_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "still-supported" in {v.rule_id for v in res_big_ret.violations}
    res_big_move = validate_staged_form(
        _ws_obj(ws), reg_stale, move_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "moves-fact" in {v.rule_id for v in res_big_move.violations}
    monkeypatch.setattr("products.knowledge_writer.facts_cli.limits.MAX_SOURCE_FILE_BYTES", 2 * 1024 * 1024)

    # 2. Non-UTF-8 file
    legacy_file.write_bytes(b"\xff\xfe\xfd\x80")
    res_bin_ret = validate_staged_form(
        _ws_obj(ws), reg_stale, retire_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "still-supported" in {v.rule_id for v in res_bin_ret.violations}
    res_bin_move = validate_staged_form(
        _ws_obj(ws), reg_stale, move_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "moves-fact" in {v.rule_id for v in res_bin_move.violations}

    # 3. Unparseable Python SyntaxError
    legacy_file.write_text("def broken(:\n    pass\n", encoding="utf-8")
    res_syn_ret = validate_staged_form(
        _ws_obj(ws), reg_stale, retire_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "still-supported" in {v.rule_id for v in res_syn_ret.violations}
    res_syn_move = validate_staged_form(
        _ws_obj(ws), reg_stale, move_form, mode=ValidationMode.VERIFY, diff_path=diff_file, docs_base=docs_base
    )
    assert "moves-fact" in {v.rule_id for v in res_syn_move.violations}

    # Missing --diff raises FactsValidationError naming the path
    missing_diff = tmp_path / "does-not-exist.patch"
    with pytest.raises(FactsValidationError, match="does-not-exist.patch"):
        validate_staged_form(
            _ws_obj(ws), reg, _base_form(), mode=ValidationMode.VERIFY, diff_path=missing_diff, docs_base=docs_base
        )


def test_retirement_replaced_by_and_duplicate_retired_and_updating_conflict(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    reg_gone = replace(
        reg,
        facts={**reg.facts, "PROD-PY-F-0001": replace(reg.facts["PROD-PY-F-0001"], state=FactState.GONE)},
    )
    bad_repl_form = _base_form(
        retired=(
            StagedFactRetirement(
                code="PROD-PY-F-0001",
                prev_state=FactState.GONE,
                reason="Removed.",
                replaced_by="NEW-MISSING",
            ),
        )
    )
    res_bad_repl = validate_staged_form(
        _ws_obj(ws), reg_gone, bad_repl_form, mode=ValidationMode.VERIFY, docs_base=docs_base
    )
    assert ("unknown-fact", "PROD-PY-F-0001") in {(v.rule_id, v.target) for v in res_bad_repl.violations}
    plan_bad_repl = plan_settle_merged(_ws_obj(ws), reg_gone, bad_repl_form)
    assert len(plan_bad_repl.applied_retirements) == 0
    assert ("must:unknown-fact", "PROD-PY-F-0001") in {(s.rule, s.target) for s in plan_bad_repl.skipped}

    dup_ret_form = _base_form(
        retired=(
            StagedFactRetirement(code="PROD-PY-F-0001", prev_state=FactState.GONE, reason="Removed once."),
            StagedFactRetirement(code="PROD-PY-F-0001", prev_state=FactState.GONE, reason="Removed twice."),
        ),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-003",
                page=OVERVIEW_PAGE,
                line=11,
                prev_state=ClaimState.FRESH,
                prev_codes=("PROD-PY-F-0001",),
                codes=("PROD-API-F-0001",),
                text="Configure legacy syncs from the Syncs endpoint.",
                existed_before_run=True,
                why="Re-bound.",
            ),
        ),
        exceptions=(StagedException(rule="claim-unchanged", target="CLM-003", why="Kept text."),),
    )
    res_dup_ret = validate_staged_form(
        _ws_obj(ws), reg_gone, dup_ret_form, mode=ValidationMode.VERIFY, docs_base=docs_base
    )
    assert ("duplicate", "PROD-PY-F-0001") in {(v.rule_id, v.target) for v in res_dup_ret.violations}
    plan_dup_ret = plan_settle_merged(_ws_obj(ws), reg_gone, dup_ret_form)
    assert len(plan_dup_ret.applied_retirements) == 1
    assert ("must:duplicate", "PROD-PY-F-0001") in {(s.rule, s.target) for s in plan_dup_ret.skipped}


def test_line_shift_after_paragraph_deletion_avoids_overlap_deadlock(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    reg = load_register(ws.facts_dir, PRODUCT)
    docs_base = ws.env["FACTS_DOCS_BASE"]

    # Delete CLM-001 (line 7) so CLM-002/CLM-003/CLM-004 shift up; add a new paragraph at vacated line 13
    overview_file = ws.docs_dir / OVERVIEW_PAGE
    orig_text = overview_file.read_text(encoding="utf-8")
    clm1_text = reg.claims["CLM-001"].text
    new_para = "New paragraph occupying the line number vacated by shifted CLM-004."
    edited = orig_text.replace(f"{clm1_text}\n\n", "") + f"\n{new_para}\n"
    overview_file.write_text(edited, encoding="utf-8")

    pieces = split_mdx(OVERVIEW_PAGE, edited)
    new_piece = next(p for p in pieces if p.text == new_para)
    clm2_shifted = next(p for p in pieces if p.text == reg.claims["CLM-002"].text)
    assert new_piece.start_line == reg.claims["CLM-004"].line

    ok_form = _base_form(
        removed_claims=(StagedClaimRemoval(claim_id="CLM-001", why="Deleted old intro."),),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-NEW-SHIFT",
                page=OVERVIEW_PAGE,
                line=new_piece.start_line,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0002",),
                text=new_para,
                existed_before_run=False,
                why="Describes updated behavior.",
            ),
        ),
    )
    res_ok = validate_staged_form(_ws_obj(ws), reg, ok_form, mode=ValidationMode.VERIFY, docs_base=docs_base)
    assert res_ok.ok, res_ok.violations

    # Binding new on top of shifted untouched CLM-002's NEW line must still refuse new-on-existing-text
    overlap_form = _base_form(
        removed_claims=(StagedClaimRemoval(claim_id="CLM-001", why="Deleted old intro."),),
        bindings=(
            StagedClaimBinding(
                claim_id="CLM-NEW-BAD",
                page=OVERVIEW_PAGE,
                line=clm2_shifted.start_line,
                prev_state=ClaimState.UNBOUND,
                prev_codes=(),
                codes=("PROD-API-F-0002",),
                text=clm2_shifted.text,
                existed_before_run=False,
                why="Illegally re-binding shifted CLM-002 as new.",
            ),
        ),
    )
    res_bad = validate_staged_form(_ws_obj(ws), reg, overlap_form, mode=ValidationMode.VERIFY, docs_base=docs_base)
    assert ("new-on-existing-text", "CLM-NEW-BAD") in {(v.rule_id, v.target) for v in res_bad.violations}


def test_staged_version_rejection_tmp_filtering_and_git_dir_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = given_workspace(tmp_path)
    bad_ver_file = tmp_path / "unsupported_ver.json"
    bad_ver_file.write_text('{"version": 99, "product": "sample-product", "run_id": "r1"}\n', encoding="utf-8")
    with pytest.raises(FactsValidationError, match="Unsupported staged change format version"):
        load_staged_change(bad_ver_file)

    repo_root = ws.facts_dir.parent
    git_cfg = [
        "git",
        "-C",
        str(repo_root),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run([*git_cfg, "init", "-q"], check=True)
    subprocess.run([*git_cfg, "add", "-A"], check=True)
    subprocess.run([*git_cfg, "commit", "-q", "-m", "init"], check=True)
    (ws.facts_dir / "facts" / PRODUCT / ".api.jsonl.orphan.tmp").write_text("{}\n", encoding="utf-8")
    (ws.facts_dir / "facts" / PRODUCT / "ui.jsonl").write_text("{}\n", encoding="utf-8")

    monkeypatch.setenv("GIT_DIR", str(tmp_path / "bogus-git-dir"))
    head_sha, patches = collect_git_staged_files(repo_root, PRODUCT)
    assert head_sha
    patch_paths = {p.path for p in patches}
    assert f"facts/facts/{PRODUCT}/ui.jsonl" in patch_paths
    assert not any(p.endswith(".tmp") for p in patch_paths)
