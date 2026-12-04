"""Rules for `export` and merge: attribution of docs changes, claim state, and handling invalidated facts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .conftest import (
    OVERVIEW_PAGE,
    SampleWorkspace,
    add_claim_fact,
    add_docsmap_piece,
    advance_docs_base,
    append_docs,
    assert_refused,
    change_source_file,
    clean_server_from,
    clone_workspace,
    docsmap_piece_at,
    docsmap_piece_for_claim,
    docsmap_pieces,
    git_commit_docs,
    given_new_code,
    given_workspace,
    propose_args,
    replace_docs_text,
    sync_merged_changes,
    with_env,
    without_env,
    write_patch,
    write_staged_form,
)

LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
LIMIT_SENTENCE_12MB = "Batch requests support payloads up to 12 MB by default."
LEGACY_SENTENCE = "Configure legacy syncs from the Syncs endpoint."
EDIT_LIMIT_ARGS = [
    "edit",
    "PROD-API-F-0002",
    "--summary",
    "Caps default batch payload size at 12 MB.",
    "--pin",
    "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
    "--quote",
    "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
]


def _export(ws: SampleWorkspace, run_id: str = "run-1"):
    return ws.run(["export", "--out", str(ws.root / f"{run_id}.json")], role="writer", run_id=run_id)


def _export_json(ws: SampleWorkspace, run_id: str = "run-1") -> dict:
    out = ws.root / f"{run_id}.json"
    ws.run_json(["export", "--out", str(out)], role="writer", run_id=run_id)
    return json.loads(out.read_text())


def _settle_merged(sandbox: SampleWorkspace, server: SampleWorkspace, run_id: str = "run-1") -> dict:
    out = sandbox.root / f"{run_id}.json"
    server = sync_merged_changes(sandbox, server)
    return server.run_json(["settle", run_id, "--pr", "8", "--merged", "--staged", str(out)], role="server")


def _bind_json(ws: SampleWorkspace, *args: str, run_id: str = "run-1") -> dict:
    return ws.run_json(["bind", OVERVIEW_PAGE, *args], role="writer", run_id=run_id)


def _drift_limit(ws: SampleWorkspace) -> str:
    patch = change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")
    ws.run_json(
        ["check", "--repo", "app", "--commit", "c2", "--diff", str(write_patch(ws, "d.patch", patch))], role="judge"
    )
    return patch


# --- Attribution at export ---


def test_export_refuses_an_appended_sentence_with_no_binding(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_export_ignores_a_binding_staged_under_another_run(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "Bound by run-0.", run_id="run-0")

    res = _export(ws, run_id="run-1")
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_export_accepts_a_sentence_bound_with_codes_and_why(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    why = "Restates the batch validation fact."
    _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", why)

    form = _export_json(ws)
    [binding] = form["staged"]["bindings"]
    assert binding["line"] == line and binding["codes"] == ["PROD-API-F-0001"]
    assert binding["why"] == why


def test_export_accepts_a_structural_transition_and_merge_saves_it(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    line = append_docs(ws, "The next sections cover each limit in turn.")
    why = "Transition into the limit sections."
    _bind_json(ws, "--line", str(line), "--structural", "--why", why)

    _export_json(ws)
    server = clean_server_from(ws, tmp_path / "server")
    _settle_merged(ws, server)
    piece = docsmap_piece_at(server, line)
    assert piece["state"] == "structural" and piece["why"] == why
    assert piece["text"] == "The next sections cover each limit in turn."


def test_export_refuses_a_new_heading_with_no_declaration(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "## Retention")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_export_refuses_unbound_text_on_a_new_page(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    page = "contents/docs/sample-product/retention.mdx"
    (ws.docs_dir / page).write_text("---\ntitle: Retention\n---\n\nBatches are kept for 30 days.\n")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{page}:5" in res.stderr


def test_export_refuses_a_rewritten_sentence_that_was_not_rebound(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, "Batch requests accept payloads of up to 5 MB by default.")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:9" in res.stderr


def test_export_needs_an_explicit_docs_base(tmp_path: Path) -> None:
    ws = without_env(given_workspace(tmp_path), "FACTS_DOCS_BASE")

    assert_refused(_export(ws), "docs-base-present")


def test_export_measures_from_the_recorded_base_not_the_docs_head(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    git_commit_docs(ws, "Commit the sentence so it is no longer a working-tree change.")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_export_refuses_a_sentence_bound_only_to_a_prose_reference(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    bound = _bind_json(ws, "--line", str(line), "--prose", "spec#validation", "--why", "Points at the validation spec.")

    res = _export(ws)
    assert_refused(res, "no-fact")
    assert bound["claimId"] in res.stderr


def test_export_names_each_new_sentence_left_unbound(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    bound_line = append_docs(ws, "Every batch item is validated before ingestion.")
    unbound_line = append_docs(ws, "Empty batches are rejected.")
    _bind_json(ws, "--line", str(bound_line), "--codes", "PROD-API-F-0001", "--why", "Restates validation.")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{unbound_line}" in res.stderr
    assert f"{OVERVIEW_PAGE}:{bound_line}" not in res.stderr


def test_export_refuses_a_sentence_rewritten_after_it_was_bound(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "Restates validation.")
    replace_docs_text(ws, "Every batch item is validated before ingestion.", "Every batch item is always accepted.")

    res = _export(ws)
    assert_refused(res, "binding-text-on-page")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_export_checks_binding_text_at_its_own_piece_not_anywhere_on_page(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    original = "First new sentence about batch validation."
    rewritten = "Second new sentence about batch validation."
    line_a = append_docs(ws, original)
    _bind_json(ws, "--line", str(line_a), "--codes", "PROD-API-F-0001", "--why", "States validation.")
    replace_docs_text(ws, original, rewritten)
    line_b = append_docs(ws, original)
    _bind_json(ws, "--line", str(line_b), "--codes", "PROD-API-F-0001", "--why", "Moved copy.")

    res = _export(ws)
    assert_refused(res, "binding-text-on-page")
    assert f"{OVERVIEW_PAGE}:{line_a}" in res.stderr


def test_export_refuses_a_deleted_claim_with_no_removal(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")

    res = _export(ws)
    assert_refused(res, "unattributed-text")
    assert "CLM-002" in res.stderr


@pytest.mark.parametrize(
    "page",
    [
        "contents/docs/_snippets/batch.mdx",
        "contents/docs/alerts/overview.mdx",
        "contents/docs/sample-product-evil/x.mdx",
    ],
    ids=["snippet", "other-product", "prefix-sibling"],
)
def test_export_refuses_docs_text_beyond_the_products_docs_roots(tmp_path: Path, page: str) -> None:
    ws = given_workspace(tmp_path)
    (ws.docs_dir / page).parent.mkdir(parents=True, exist_ok=True)
    if page.endswith("overview.mdx"):
        (ws.docs_dir / page).write_text("---\ntitle: Alerts\n---\n\nAlerts fire on failed syncs.\n")
        ws = advance_docs_base(ws, "Add the alerts page to the base.")
        replace_docs_text(ws, "Alerts fire on failed syncs.", "Alerts fire on every failed sync.", page=page)
    else:
        (ws.docs_dir / page).write_text("Batches are capped by size.\n")

    res = _export(ws)
    assert_refused(res, "outside-roots")
    assert page in res.stderr


def test_export_ignores_a_stale_fact_outside_the_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _drift_limit(ws)
    ws = given_new_code(ws)

    _export_json(ws)


def test_export_accepts_a_run_with_no_docs_change(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    ws.run_json(propose_args(), role="writer", run_id="run-1")

    form = _export_json(ws)
    assert form["staged"]["bindings"] == []
    assert form["branch_outcome"] == "facts_only"


def test_export_sets_branch_outcome_from_bindings_removals_and_docs_diff(tmp_path: Path) -> None:
    ws_clean = given_new_code(given_workspace(tmp_path / "clean"))
    ws_clean.run_json(propose_args(), role="writer", run_id="run-1")
    assert _export_json(ws_clean)["branch_outcome"] == "facts_only"

    ws_bound = given_new_code(given_workspace(tmp_path / "bound"))
    code = ws_bound.run_json(propose_args(), role="writer", run_id="run-1")["code"]
    _bind_json(ws_bound, "--claim", "CLM-001", "--codes", f"PROD-API-F-0001,{code}", "--why", "Cites trace links.")
    assert _export_json(ws_bound)["branch_outcome"] == "facts_and_docs"

    ws_heading = given_workspace(tmp_path / "heading")
    replace_docs_text(ws_heading, "## Events and limits\n\n", "")
    assert _export_json(ws_heading)["branch_outcome"] == "facts_and_docs"


# --- Claim state on merge ---


def _contradict_limit(ws: SampleWorkspace) -> None:
    _drift_limit(ws)
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")


def _contradict_limit_and_edit_fact(ws: SampleWorkspace) -> None:
    _contradict_limit(ws)
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")


def test_export_refuses_a_contradicted_claim_the_run_did_not_rebind(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _contradict_limit_and_edit_fact(ws)

    res = _export(ws)
    assert_refused(res, "claim-unresolved")
    assert "CLM-002" in res.stderr


def test_export_refuses_an_ignored_contradicted_claim_in_the_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    validator = (ws.source_dir / "src/ingest/validator.rs").read_text()
    patch = change_source_file(
        ws, "src/ingest/validator.rs", validator.replace("!payload.is_empty()", "payload.len() >= 1")
    )
    patch_path = write_patch(ws, "change.patch", patch)
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["recheck"]] == ["PROD-API-F-0001"]
    ws.run_json("judge CLM-001 --contradicted --reason 'Empty check behaviour changed.'", role="judge")

    res = _export(ws)
    assert_refused(res, "claim-unresolved")
    assert "CLM-001" in res.stderr
    assert "unhandled-fact" not in res.stderr


def test_export_refuses_a_contradicted_claim_rebound_with_unchanged_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _contradict_limit_and_edit_fact(ws)
    _bind_json(ws, "--claim", "CLM-002", "--codes", "PROD-API-F-0002", "--why", "The sentence still holds.")

    res = _export(ws)
    assert_refused(res, "claim-unchanged")
    assert "CLM-002" in res.stderr


@pytest.mark.parametrize(
    "tweaked",
    [
        "Batch requests  support payloads up to 5 MB by default.",
        "Batch requests support payloads up to 5 MB by default!",
    ],
    ids=["whitespace", "punctuation"],
)
def test_export_treats_whitespace_or_punctuation_edits_as_unchanged_text(tmp_path: Path, tweaked: str) -> None:
    ws = given_workspace(tmp_path)
    _contradict_limit_and_edit_fact(ws)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, tweaked)
    _bind_json(ws, "--claim", "CLM-002", "--codes", "PROD-API-F-0002", "--why", "Formatting edit.")

    res = _export(ws)
    assert_refused(res, "claim-unchanged")
    assert "CLM-002" in res.stderr


def test_contradicted_claim_rewritten_and_declared_structural_exports_and_merges(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _contradict_limit(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    new_text = "The next section covers batch sizes."
    why = "Now a transition sentence."
    unchanged_structural = ws.run(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-002", "--structural", "--why", why], role="writer", run_id="run-1"
    )
    assert_refused(unchanged_structural, "structural-over-facts")
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, new_text)
    declared = _bind_json(ws, "--claim", "CLM-002", "--structural", "--why", why)
    assert declared["state"] == "structural"

    _export_json(ws)
    _settle_merged(ws, server)
    piece = docsmap_piece_at(server, 9)
    assert piece["state"] == "structural" and piece["facts"] == [] and piece["text"] == new_text
    assert piece["why"] == why


def test_removal_resolves_a_contradicted_claim_and_merge_drops_it(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _contradict_limit(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")
    why = "The cap now lives on the limits page."
    removed = _bind_json(ws, "--claim", "CLM-002", "--removed", "--why", why)
    assert removed["claimId"] == "CLM-002" and removed["removed"] is True

    form = _export_json(ws)
    assert form["staged"]["removed_claims"] == [{"claimId": "CLM-002", "why": why}]
    settled = _settle_merged(ws, server)
    assert settled["removedClaims"] == ["CLM-002"]
    assert all("CLM-002" not in p["claimCodes"] for p in docsmap_pieces(server))


def test_merge_keeps_a_fresh_claim_rebound_unchanged_with_an_added_code_fresh(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path / "sandbox"))
    server = clone_workspace(ws, tmp_path / "server")
    code = ws.run_json(propose_args(), role="writer", run_id="run-1")["code"]
    _bind_json(ws, "--claim", "CLM-001", "--codes", f"PROD-API-F-0001,{code}", "--why", "Also cites trace links.")

    _export_json(ws)
    _settle_merged(ws, server)
    piece = docsmap_piece_for_claim(server, "CLM-001")
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001", code]


def _delete_legacy_and_check(ws: SampleWorkspace) -> None:
    change_source_file(ws, "products/sample_product/backend/legacy_sync.py", None)
    ws.run_json("check --repo app --commit c2", role="judge")


def _retire_legacy_fact(ws: SampleWorkspace) -> None:
    _delete_legacy_and_check(ws)
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync module."], role="writer", run_id="run-1")


def _remove_legacy_claim(ws: SampleWorkspace) -> dict:
    replace_docs_text(ws, LEGACY_SENTENCE + "\n\n", "")
    return _bind_json(ws, "--claim", "CLM-003", "--removed", "--why", "The legacy sync endpoint is gone.")


def test_export_refuses_a_retirement_that_strands_a_claim(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _retire_legacy_fact(ws)

    res = _export(ws)
    assert_refused(res, "claim-stranded")
    assert "CLM-003" in res.stderr


def test_retirement_with_a_removal_exports_and_merge_drops_the_claim(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _delete_legacy_and_check(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync module."], role="writer", run_id="run-1")
    _remove_legacy_claim(ws)

    _export_json(ws)
    assert _settle_merged(ws, server)["removedClaims"] == ["CLM-003"]
    assert all("CLM-003" not in p["claimCodes"] for p in docsmap_pieces(server))


def test_export_refuses_a_stranded_claim_rebound_with_unchanged_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _retire_legacy_fact(ws)
    _bind_json(ws, "--claim", "CLM-003", "--codes", "PROD-API-F-0001", "--why", "Cites validation instead.")

    res = _export(ws)
    assert_refused(res, "claim-unchanged")
    assert "CLM-003" in res.stderr


def test_merge_freshens_a_stranded_claim_rebound_with_new_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _delete_legacy_and_check(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync module."], role="writer", run_id="run-1")
    new_text = "Batch items are validated before any sync runs."
    replace_docs_text(ws, LEGACY_SENTENCE, new_text)
    _bind_json(ws, "--claim", "CLM-003", "--codes", "PROD-API-F-0001", "--why", "Rewritten around validation.")

    _export_json(ws)
    _settle_merged(ws, server)
    piece = docsmap_piece_for_claim(server, "CLM-003")
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"] and piece["text"] == new_text


def test_merge_leaves_a_claim_with_a_surviving_fact_stale(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    add_claim_fact(ws, "CLM-003", "PROD-API-F-0001")
    _delete_legacy_and_check(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync module."], role="writer", run_id="run-1")

    _export_json(ws)
    _settle_merged(ws, server)
    piece = docsmap_piece_for_claim(server, "CLM-003")
    assert piece["state"] == "stale" and piece["facts"] == ["PROD-API-F-0001"]


def test_merge_freshens_only_a_rebound_claim_and_saves_the_merged_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _contradict_limit(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, LIMIT_SENTENCE_12MB)
    _bind_json(ws, "--claim", "CLM-002", "--codes", "PROD-API-F-0002", "--why", "States the new 12 MB cap.")

    _export_json(ws)
    settled = _settle_merged(ws, server)
    assert {"claimId": "CLM-002", "from": "contradicted", "to": "fresh"} in settled["claims"]
    piece = docsmap_piece_for_claim(server, "CLM-002")
    assert piece["state"] == "fresh"
    assert "12 MB" in piece["text"] and piece["lines"] == [9, 9]


def test_merge_keeps_an_untouched_unjudged_stale_claim_stale(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _drift_limit(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")

    _export_json(ws)
    settled = _settle_merged(ws, server)
    assert all(c["claimId"] != "CLM-002" for c in settled["claims"])
    assert docsmap_piece_for_claim(server, "CLM-002")["state"] == "stale"


# --- Facts first at export ---


@pytest.mark.parametrize("bucket", ["stale", "gone"])
def test_export_refuses_while_an_invalidated_fact_in_the_diff_is_unhandled(tmp_path: Path, bucket: str) -> None:
    ws = given_workspace(tmp_path)
    if bucket == "stale":
        code = "PROD-API-F-0002"
        patch = change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")
    else:
        code = "PROD-PY-F-0001"
        patch = change_source_file(ws, "products/sample_product/backend/legacy_sync.py", None)
    ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", patch))})
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", ws.env["FACTS_DIFF"]], role="judge")
    assert [f["code"] for f in checked["facts"][bucket]] == [code]

    res = _export(ws)
    assert_refused(res, "unhandled-fact")
    assert code in res.stderr

    if bucket == "stale":
        ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    else:
        ws.run_json(["retire", code, "--reason", "Removed sync module."], role="writer", run_id="run-1")
        _remove_legacy_claim(ws)
    _export_json(ws)


def test_export_ignores_invalidated_facts_when_no_change_is_given(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _drift_limit(ws)

    _export_json(ws)


# --- Rules that hold by piece, not by text ---

CLM_001_TEXT = "The service validates `$batch_item` properties before ingestion."


def test_removal_is_by_piece_when_the_same_sentence_appears_twice(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    page_path = ws.docs_dir / OVERVIEW_PAGE
    base_text = page_path.read_text()
    line = append_docs(ws, CLM_001_TEXT)
    add_docsmap_piece(ws, "CLM-006", line, CLM_001_TEXT, ["PROD-API-F-0001"])
    ws = advance_docs_base(ws, "The base holds the sentence twice, each with its own claim.")
    server = clone_workspace(ws, tmp_path / "server")

    page_path.write_text(base_text)
    _bind_json(ws, "--claim", "CLM-006", "--removed", "--why", "The repeat was redundant.")
    _export_json(ws)
    assert _settle_merged(ws, server)["removedClaims"] == ["CLM-006"]
    piece = docsmap_piece_for_claim(server, "CLM-001")
    assert piece["lines"] == [7, 7] and piece["facts"] == ["PROD-API-F-0001"] and piece["state"] == "fresh"


def test_a_new_binding_may_repeat_text_found_elsewhere_on_the_page(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    line = append_docs(ws, CLM_001_TEXT)
    bound = _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "Repeats the rule in a summary.")
    assert bound["claimId"] != "CLM-001"

    _export_json(ws)
    server = clean_server_from(ws, tmp_path / "server")
    _settle_merged(ws, server)
    assert docsmap_piece_at(server, line)["state"] == "fresh"
    assert docsmap_piece_for_claim(server, "CLM-001")["lines"] == [7, 7]


@pytest.mark.parametrize("entry", ["export", "verify"])
def test_deleting_an_unclaimed_heading_needs_no_declaration(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, "## Events and limits\n\n", "")

    if entry == "export":
        _export_json(ws)
    else:
        form = write_staged_form(ws.root / "empty-form.json", run_id="run-f")
        out = ws.run_json(["verify", "run-f", "--staged", str(form)], role="server")
        assert out["ok"] is True
