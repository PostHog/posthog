"""Rules for `bind`: attribution, bind targets, and citing only reconciled facts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .conftest import (
    OVERVIEW_PAGE,
    SampleWorkspace,
    add_docsmap_piece,
    advance_docs_base,
    append_docs,
    assert_refused,
    change_source_file,
    clean_server_from,
    clone_workspace,
    docsmap_piece_at,
    given_new_code,
    given_workspace,
    propose_args,
    replace_docs_text,
    sync_merged_changes,
    write_patch,
)

LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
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


def _bind(ws: SampleWorkspace, *args: str, run_id: str = "run-1"):
    return ws.run(["bind", OVERVIEW_PAGE, *args], role="writer", run_id=run_id)


def _bind_json(ws: SampleWorkspace, *args: str, run_id: str = "run-1") -> dict:
    return ws.run_json(["bind", OVERVIEW_PAGE, *args], role="writer", run_id=run_id)


def _export_and_merge(ws: SampleWorkspace, dest: Path, run_id: str = "run-1") -> tuple[SampleWorkspace, dict]:
    out = ws.root / f"{run_id}.json"
    ws.run_json(["export", "--out", str(out)], role="writer", run_id=run_id)
    server = clean_server_from(ws, dest)
    settled = server.run_json(["settle", run_id, "--pr", "7", "--merged", "--staged", str(out)], role="server")
    return server, settled


# --- Attribution on bind ---


def test_bind_needs_a_reason_and_refuses_a_blank_one(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    why = "Restates the batch validation fact for readers of the limits section."

    bound = _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", why)
    assert bound["why"] == why and bound["codes"] == ["PROD-API-F-0001"]

    assert _bind(ws, "--line", str(line), "--codes", "PROD-API-F-0001").exit_code == 2
    assert_refused(_bind(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "   "), "reason-required")


def test_bind_structural_declares_text_that_states_no_code_behavior(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "The next sections cover each limit in turn.")

    declared = _bind_json(ws, "--line", str(line), "--structural", "--why", "Transition into the limit sections.")
    assert declared["state"] == "structural" and declared["codes"] == []

    with_codes = _bind(ws, "--line", str(line), "--structural", "--codes", "PROD-API-F-0001", "--why", "x")
    assert with_codes.exit_code == 2
    with_prose = _bind(ws, "--line", str(line), "--structural", "--prose", "spec#limits", "--why", "x")
    assert with_prose.exit_code == 2


def test_bind_rule_is_stored_and_round_tripped(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    line = append_docs(ws, "## Retention")
    why = "Heading that opens the retention section."

    bound = _bind_json(ws, "--line", str(line), "--structural", "--why", why, "--rule", "heading-rule-1")
    assert bound["rule"] == "heading-rule-1" and bound["why"] == why

    server, _ = _export_and_merge(ws, tmp_path / "server")
    piece = docsmap_piece_at(server, line)
    assert piece["state"] == "structural"
    assert piece["why"] == why and piece["rule"] == "heading-rule-1"


def test_bound_reason_reaches_the_docsmap_after_merge(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    why = "Restates the batch validation fact."
    _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", why)

    server, _ = _export_and_merge(ws, tmp_path / "server")
    piece = docsmap_piece_at(server, line)
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"]
    assert piece["why"] == why
    assert "rule" not in piece or piece["rule"] is None


def test_bind_and_settle_accept_binding_facts_to_an_existing_unclaimed_heading(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    why = "Section heading names the validated events area."
    bound = _bind_json(ws, "--line", "5", "--codes", "PROD-API-F-0001", "--why", why)
    assert bound["line"] == 5 and bound["codes"] == ["PROD-API-F-0001"]

    server, settled = _export_and_merge(ws, tmp_path / "server")
    assert settled["skipped"] == []
    piece = docsmap_piece_at(server, 5)
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"]
    assert piece["claimCodes"] == ["CLM-005"] and piece["why"] == why


def test_bind_and_settle_accept_binding_an_existing_unbound_piece_with_line(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    sentence = "Every batch item is validated before ingestion."
    line = append_docs(ws, sentence)
    add_docsmap_piece(ws, None, line, sentence, [], state="unbound")
    ws = advance_docs_base(ws, "Base already holds an unclaimed unbound piece.")
    server = clone_workspace(ws, tmp_path / "server")

    why = "Binds the previously unbound sentence."
    bound = _bind_json(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", why)
    assert bound["line"] == line and bound["codes"] == ["PROD-API-F-0001"]

    form = ws.root / "run-1.json"
    ws.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
    server = sync_merged_changes(ws, server)
    verified = server.run_json(["verify", "run-1", "--staged", str(form)], role="server")
    assert verified["ok"] is True
    settled = server.run_json(["settle", "run-1", "--pr", "7", "--merged", "--staged", str(form)], role="server")
    assert settled["skipped"] == []
    piece = docsmap_piece_at(server, line)
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"]
    assert piece["claimCodes"] == ["CLM-005"] and piece["why"] == why


# --- Bind targets ---


@pytest.mark.parametrize("line", [6, 99], ids=["blank-line", "past-end"])
def test_bind_refuses_a_line_that_is_not_on_the_page(tmp_path: Path, line: int) -> None:
    ws = given_workspace(tmp_path)
    res = _bind(ws, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "Made-up target.")
    assert_refused(res, "line-on-page")


def test_bind_covers_the_whole_piece_that_holds_the_line(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    first = append_docs(ws, "Large batches are split before upload.\nEach part stays under the size cap.")

    bound = _bind_json(ws, "--line", str(first + 1), "--codes", "PROD-API-F-0002", "--why", "Explains the size cap.")
    assert bound["line"] == first and bound["endLine"] == first + 1


def test_bind_claim_and_line_together_reanchor_a_moved_claim(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(
        ws,
        LIMIT_SENTENCE_5MB,
        "Sizing depends on the request.\n\nBatch requests accept payloads of up to 5 MB by default.",
    )

    bound = _bind_json(
        ws, "--claim", "CLM-002", "--line", "11", "--codes", "PROD-API-F-0002", "--why", "States the 5 MB cap."
    )
    assert bound["claimId"] == "CLM-002" and bound["line"] == 11


# --- Facts first on bind ---


def _invalidate(ws: SampleWorkspace, state: str) -> tuple[str, str]:
    if state == "stale":
        patch = change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")
        argv = ["check", "--repo", "app", "--commit", "c2", "--diff", str(write_patch(ws, "s.patch", patch))]
        claim_id, code = "CLM-002", "PROD-API-F-0002"
    elif state == "recheck":
        text = (ws.source_dir / "src/ingest/validator.rs").read_text()
        change_source_file(ws, "src/ingest/validator.rs", text.replace("!payload.is_empty()", "payload.len() >= 1"))
        argv = ["check", "--repo", "app", "--commit", "c2"]
        claim_id, code = "CLM-001", "PROD-API-F-0001"
    else:
        change_source_file(ws, "products/sample_product/backend/legacy_sync.py", None)
        argv = ["check", "--repo", "app", "--commit", "c2"]
        claim_id, code = "CLM-003", "PROD-PY-F-0001"
    checked = ws.run_json(argv, role="judge")
    assert [f["code"] for f in checked["facts"][state]] == [code]
    return claim_id, code


@pytest.mark.parametrize("state", ["stale", "recheck", "gone"])
def test_bind_refuses_a_fact_the_run_has_not_reconciled(tmp_path: Path, state: str) -> None:
    ws = given_workspace(tmp_path)
    claim_id, code = _invalidate(ws, state)

    res = _bind(ws, "--claim", claim_id, "--codes", code, "--why", "Re-cites the fact.")
    assert_refused(res, "unreconciled-fact")


def test_bind_accepts_a_stale_fact_once_this_run_edits_it(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    claim_id, code = _invalidate(ws, "stale")
    args = ("--claim", claim_id, "--codes", code, "--why", "States the new cap.")
    assert_refused(_bind(ws, *args), "unreconciled-fact")

    ws.run_json(
        [
            "edit",
            code,
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-1",
    )
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, "Batch requests support payloads up to 12 MB by default.")
    bound = _bind_json(ws, *args)
    assert bound["claimId"] == claim_id and bound["pendingRunId"] == "run-1"
    assert_refused(_bind(ws, *args, run_id="run-2"), "unreconciled-fact")


@pytest.mark.parametrize("stager", ["proposed", "updating"])
def test_bind_refuses_a_fact_staged_by_another_run(tmp_path: Path, stager: str) -> None:
    ws = given_workspace(tmp_path)
    if stager == "proposed":
        ws = given_new_code(ws)
        code = ws.run_json(propose_args(), role="writer", run_id="run-a")["code"]
        line = append_docs(ws, "Open trace links directly from batch spans.")
        args: tuple[str, ...] = ("--line", str(line), "--codes", code, "--why", "Describes trace links.")
    else:
        _, code = _invalidate(ws, "stale")
        ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-a")
        args = ("--claim", "CLM-002", "--codes", code, "--why", "States the new cap.")

    assert_refused(_bind(ws, *args, run_id="run-b"), "unreconciled-fact")


# --- Batch bindings, structural declarations and removals ---


def test_bind_batch_entries_need_a_reason(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")
    why = "Restates the batch validation fact."

    def batch(entry: dict) -> str:
        return json.dumps({"bindings": [{"line": line, "codes": ["PROD-API-F-0001"], **entry}]})

    argv = ["bind", OVERVIEW_PAGE, "--run", "run-1", "--stdin"]
    bound = ws.run_json(argv, role="writer", stdin_text=batch({"why": why}))
    assert [b["why"] for b in bound["bindings"]] == [why]

    assert ws.run(argv, role="writer", stdin_text=batch({})).exit_code == 2
    assert_refused(ws.run(argv, role="writer", stdin_text=batch({"why": "  "})), "reason-required")


def test_bind_refuses_structural_over_an_unchanged_claim_that_cites_facts(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)

    res = _bind(ws, "--claim", "CLM-001", "--structural", "--why", "Treat it as framing.")
    assert_refused(res, "structural-over-facts")


def test_bind_refuses_removing_a_claim_whose_text_is_on_the_page(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)

    res = _bind(ws, "--claim", "CLM-001", "--removed", "--why", "Pretend it was deleted.")
    assert_refused(res, "removal-text-gone")


def test_bind_refuses_removing_a_claim_with_a_blank_reason(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")

    res = _bind(ws, "--claim", "CLM-002", "--removed", "--why", "   ")
    assert_refused(res, "reason-required")


def test_bind_refuses_an_entry_with_no_codes_no_prose_and_not_structural(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is validated before ingestion.")

    assert _bind(ws, "--line", str(line), "--why", "Missing target kind.").exit_code == 2
    batch = json.dumps({"bindings": [{"line": line, "why": "Missing target kind."}]})
    assert ws.run(["bind", OVERVIEW_PAGE, "--run", "run-1", "--stdin"], role="writer", stdin_text=batch).exit_code == 2
