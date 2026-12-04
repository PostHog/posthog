"""Rules for server-side settlement: pin recomputation, claim/retirement rules, merged-page anchoring, and code remapping."""

from __future__ import annotations

import json
import base64
from pathlib import Path

import pytest

from .conftest import (
    COUNT_ITEMS_QUOTE,
    COUNT_ITEMS_RS,
    EXPORTS_PATH,
    EXPORTS_PIN,
    EXPORTS_PY,
    EXPORTS_QUOTE,
    EXPORTS_SYMBOL,
    LINKS_PATH,
    LINKS_PIN,
    LINKS_PY,
    LINKS_QUOTE,
    LINKS_SYMBOL,
    OVERVIEW_PAGE,
    SampleWorkspace,
    add_source_file,
    append_docs,
    append_to_source_file,
    change_source_file,
    code_md5,
    contest,
    docsmap_piece_at,
    docsmap_piece_for_claim,
    docsmap_piece_with_text,
    docsmap_pieces,
    exception,
    given_new_code,
    given_workspace,
    pin_dict,
    propose_args,
    read_codes_file,
    read_fact_rows,
    refused_at_verify_skipped_at_settle,
    register_snapshot,
    replace_docs_text,
    skip_entry,
    with_env,
    write_patch,
    write_staged_form,
)

CLM_001_TEXT = "The service validates `$batch_item` properties before ingestion."
LIMITS_PATH = "src/ingest/limits.rs"
NEW_LIMITS = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
VALIDATOR_PATH = "src/ingest/validator.rs"
LEGACY_PATH = "products/sample_product/backend/legacy_sync.py"
LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
VALIDATION_SENTENCE = "Every batch item is validated before ingestion."
LINKS_SENTENCE = "Open trace links directly from batch spans."
EXPORTS_SENTENCE = "Export a batch report for any team."
ENTRIES = ["verify", "settle"]


def _server_check(ws: SampleWorkspace, entry: str, run_id: str, form: Path):
    if entry == "verify":
        return ws.run(["verify", run_id, "--staged", str(form)], role="server")
    return ws.run(["settle", run_id, "--pr", "9", "--merged", "--staged", str(form)], role="server")


def _settle_json(ws: SampleWorkspace, run_id: str, form: Path, outcome: str = "--merged") -> dict:
    return ws.run_json(["settle", run_id, "--pr", "9", outcome, "--staged", str(form)], role="server")


def _verify_ok(ws: SampleWorkspace, run_id: str, form: Path, exceptions: list[dict[str, str]] | None = None) -> None:
    out = ws.run_json(["verify", run_id, "--staged", str(form)], role="server")
    assert out == {"runId": run_id, "ok": True, "exceptions": exceptions or []}


def _binding(
    claim_id: str,
    line: int,
    text: str,
    codes: list[str],
    *,
    why: str | None,
    prev_state: str = "unbound",
    prev_codes: tuple[str, ...] = (),
    existed: bool | None = None,
) -> dict[str, object]:
    binding: dict[str, object] = {
        "claimId": claim_id,
        "page": OVERVIEW_PAGE,
        "line": line,
        "prevState": prev_state,
        "prevCodes": list(prev_codes),
        "codes": codes,
        "proseRef": None,
        "text": text,
        "existedBeforeRun": bool(prev_codes) if existed is None else existed,
    }
    if why is not None:
        binding["why"] = why
    return binding


def _drift_limit_and_check(ws: SampleWorkspace, *, server_diff: bool = True) -> SampleWorkspace:
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, LIMITS_PATH, NEW_LIMITS))
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0002"]
    return with_env(ws, {"FACTS_DIFF": str(patch_path)}) if server_diff else ws


def _limit_update(quote: str, affected: list[str] | None = None) -> dict[str, object]:
    return {
        "code": "PROD-API-F-0002",
        "prevState": "fresh",
        "prevSummary": "",
        "prevPins": [],
        "summary": "Caps default batch payload size at 12 MB.",
        "pins": [pin_dict(path=LIMITS_PATH, symbol="MAX_BATCH_BYTES", quote=quote, text=NEW_LIMITS)],
        "affectedClaims": [] if affected is None else affected,
    }


def _proposal(code: str, *, path: str, symbol: str, quote: str, text: str, surface: str = "api") -> dict[str, object]:
    return {
        "code": code,
        "surface": surface,
        "summary": f"Proposed fact on {symbol}.",
        "flag": None,
        "pins": [pin_dict(path=path, symbol=symbol, quote=quote, text=text)],
    }


def _unchanged_limit_rebinding() -> dict[str, object]:
    return _binding(
        "CLM-002",
        9,
        LIMIT_SENTENCE_5MB,
        ["PROD-API-F-0002"],
        why="The sentence still holds.",
        prev_state="fresh",
        prev_codes=(),
        existed=True,
    )


def _links_proposal(code: str, quote: str = LINKS_QUOTE) -> dict[str, object]:
    return _proposal(code, path=LINKS_PATH, symbol=LINKS_SYMBOL, quote=quote, text=LINKS_PY)


def _exports_proposal(code: str) -> dict[str, object]:
    return _proposal(code, path=EXPORTS_PATH, symbol=EXPORTS_SYMBOL, quote=EXPORTS_QUOTE, text=EXPORTS_PY)


def test_settle_recomputes_pin_hashes_and_lines_from_its_source(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    proposal = _links_proposal("PROD-API-F-0011")
    proposal["pins"] = [{**proposal["pins"][0], "md5": "0" * 32, "startLine": 7, "endLine": 9}]  # type: ignore[index]
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[proposal])

    _settle_json(ws, "run-f", form)
    [row] = read_fact_rows(ws, "PROD-API-F-0011")
    assert row["lines"] == "1-2"
    assert json.loads(row["pin_json"])["code_hash"] == code_md5(LINKS_PY)


def test_after_a_closed_run_the_next_merged_run_gets_the_next_free_code(tmp_path: Path) -> None:
    server = given_workspace(tmp_path / "server")
    patches = [add_source_file(server, LINKS_PATH, LINKS_PY), add_source_file(server, EXPORTS_PATH, EXPORTS_PY)]
    server = with_env(server, {"FACTS_DIFF": str(write_patch(server, "merged.patch", *patches))})
    form_a = write_staged_form(tmp_path / "run-a.json", run_id="run-a", proposed=[_links_proposal("PROD-API-F-0011")])
    form_b = write_staged_form(tmp_path / "run-b.json", run_id="run-b", proposed=[_exports_proposal("PROD-API-F-0011")])
    before = register_snapshot(server)

    closed = _settle_json(server, "run-a", form_a, outcome="--closed")
    assert closed["facts"] == [] and closed["claims"] == [] and closed["codeReferencedHash"] is None
    assert register_snapshot(server) == before
    assert read_codes_file(server)["settledRuns"]["run-a"]["outcome"] == "closed"

    settled = _settle_json(server, "run-b", form_b)
    assert settled["remapped"] == []
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled["facts"]
    assert [r["path"] for r in read_fact_rows(server, "PROD-API-F-0011")] == [EXPORTS_PATH]
    assert all(leaf["code"] != "PROD-API-F-0011" for leaf in read_codes_file(server)["retiredLeaves"])


def test_settle_uses_its_own_register_commit_not_the_forms(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    ws.run_json(["check", "--repo", "app", "--commit", "srvc0de1", "--diff", ws.env["FACTS_DIFF"]], role="judge")
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        proposed=[_links_proposal("PROD-API-F-0011")],
        source_commit_sha="f0r6ed00",
    )

    settled = _settle_json(ws, "run-f", form)
    assert settled["codeReferencedHash"] == "srvc0de1"
    [row] = read_fact_rows(ws, "PROD-API-F-0011")
    assert json.loads(row["pin_json"])["commit"] == "srvc0de1"


def test_settle_ignores_register_files_carried_in_the_form(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    forged_row = json.dumps({"fact_code": "PROD-API-F-0999", "claim": "Forged.", "path": "x", "symbol": "y"}) + "\n"
    files = [
        {
            "path": f"facts/facts/sample-product/{name}",
            "status": "modified",
            "content_b64": base64.b64encode(content.encode()).decode(),
            "patch": "",
        }
        for name, content in (("api.jsonl", forged_row), ("forged.jsonl", forged_row))
    ]
    form = write_staged_form(
        tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011")], files=files
    )

    _settle_json(ws, "run-f", form)
    assert read_fact_rows(ws, "PROD-API-F-0999") == []
    assert [r["path"] for r in read_fact_rows(ws, "PROD-API-F-0011")] == [LINKS_PATH]
    assert {r["fact_code"] for r in read_fact_rows(ws)} >= {"PROD-API-F-0001", "PROD-API-F-0002", "PROD-API-F-0003"}


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_contradicted_claim_rebound_with_unchanged_text(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        updating=[_limit_update(NEW_LIMITS.strip(), [])],
        bindings=[_unchanged_limit_rebinding()],
        contradicted_claims=[],
    )

    if entry == "verify":
        assert "CLM-002" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "claim-unchanged", "CLM-002") is not None:
        assert docsmap_piece_for_claim(ws, "CLM-002")["state"] == "contradicted"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_structural_over_an_unchanged_claim_that_cites_facts(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    binding = {
        **_binding(
            "CLM-001",
            7,
            "The service validates `$batch_item` properties before ingestion.",
            [],
            why="Treat it as framing.",
            prev_state="structural",
            prev_codes=(),
            existed=True,
        ),
        "structural": True,
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "structural-over-facts", "CLM-001") is not None:
        piece = docsmap_piece_for_claim(ws, "CLM-001")
        assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_a_contradicted_claim_rewritten_and_declared_structural(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    new_text = "The next section covers batch sizes."
    why = "Now a transition sentence."
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, new_text)
    binding = {
        **_binding("CLM-002", 9, new_text, [], why=why, prev_state="structural", prev_codes=(), existed=True),
        "structural": True,
    }
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        updating=[_limit_update(NEW_LIMITS.strip(), [])],
        bindings=[binding],
        contradicted_claims=[],
    )

    if entry == "verify":
        _verify_ok(ws, "run-f", form)
        return
    settled = _settle_json(ws, "run-f", form)
    assert settled["skipped"] == []
    piece = docsmap_piece_at(ws, 9)
    assert piece["state"] == "structural" and piece["facts"] == [] and piece["why"] == why


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_new_binding_on_an_existing_unclaimed_piece(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    why = "Heading names the validated events section."
    binding = _binding("CLM-005", 5, "## Events and limits", ["PROD-API-F-0001"], why=why, existed=False)
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding])

    if entry == "verify":
        _verify_ok(ws, "run-f", form)
        return
    settled = _settle_json(ws, "run-f", form)
    assert settled["skipped"] == []
    piece = docsmap_piece_at(ws, 5)
    assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"] and piece["claimCodes"] == ["CLM-005"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_rejects_a_removal_for_a_claim_whose_text_is_on_the_page(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        removed_claims=[{"claimId": "CLM-001", "why": "Pretend it was deleted."}],
    )

    settled = refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "removal-text-gone", "CLM-001")
    if settled is not None:
        assert settled["removedClaims"] == []
        assert docsmap_piece_for_claim(ws, "CLM-001")["state"] == "fresh"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_gives_a_new_binding_its_own_claim_whatever_id_it_carries(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    binding = _binding("CLM-001", line, VALIDATION_SENTENCE, ["PROD-API-F-0001"], why="Restates validation.")
    assert binding["existedBeforeRun"] is False
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding])

    if entry == "verify":
        _verify_ok(ws, "run-f", form)
        return
    settled = _settle_json(ws, "run-f", form)
    assert settled["remappedClaims"] == [{"placeholder": "CLM-001", "claimId": "CLM-005"}]
    new_piece = docsmap_piece_with_text(ws, VALIDATION_SENTENCE)
    assert new_piece["claimCodes"] == ["CLM-005"] and new_piece["facts"] == ["PROD-API-F-0001"]
    original = docsmap_piece_for_claim(ws, "CLM-001")
    assert original["text"] == CLM_001_TEXT and original["lines"] == [7, 7]
    assert original["facts"] == ["PROD-API-F-0001"] and original["state"] == "fresh"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_moving_an_existing_claim_while_its_text_is_on_the_page(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    binding = _binding(
        "CLM-001",
        line,
        VALIDATION_SENTENCE,
        ["PROD-API-F-0001"],
        why="Moves the claim.",
        prev_state="unbound",
        prev_codes=(),
        existed=True,
    )
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "claim-not-moved", "CLM-001") is not None:
        assert docsmap_piece_for_claim(ws, "CLM-001")["lines"] == [7, 7]
        assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_existing_binding_for_a_claim_its_ledger_lacks(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    binding = _binding(
        "CLM-777", line, VALIDATION_SENTENCE, ["PROD-API-F-0001"], why="Restates validation.", existed=True
    )
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if entry == "verify":
        assert "CLM-777" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unknown-claim", "CLM-777") is not None:
        assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_retiring_a_fact_whose_quote_left_its_symbol(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    retirement: dict[str, object] = {
        "code": "PROD-API-F-0002",
        "prevState": "fresh",
        "reason": "The 5 MB cap is gone.",
        "replacedBy": None,
        "unboundClaims": [],
        "prevSurface": "api",
        "prevKind": "limit",
        "prevSummary": "",
        "prevPins": [],
        "prevFlag": None,
        "prevLeafKey": "",
        "prevSectionKey": "sec-limits",
        "prevInternalExecution": False,
        "prevClaims": [],
    }
    # CLM-002 would be left with no fact, so the run deletes its sentence and declares the removal.
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        retired=[retirement],
        removed_claims=[{"claimId": "CLM-002", "why": "The 5 MB cap is gone."}],
    )

    if entry == "verify":
        _verify_ok(ws, "run-f", form)
        return
    settled = _settle_json(ws, "run-f", form)
    assert {"code": "PROD-API-F-0002", "from": "stale", "to": "retired"} in settled["facts"]
    assert settled["removedClaims"] == ["CLM-002"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_update_that_moves_a_fact_onto_new_code(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    patches = [
        change_source_file(ws, LIMITS_PATH, NEW_LIMITS),
        append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS),
    ]
    patch_path = write_patch(ws, "change.patch", *patches)
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    new_body = COUNT_ITEMS_RS.lstrip("\n")
    moved_pin = pin_dict(path=VALIDATOR_PATH, symbol="count_batch_items", quote=COUNT_ITEMS_QUOTE, text=new_body)
    update = {
        **_limit_update(NEW_LIMITS.strip(), []),
        "summary": "Counts batch items against the cap.",
        "prevPins": [moved_pin],
        "pins": [moved_pin],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "moves-fact", "PROD-API-F-0002") is not None:
        assert [r["symbol"] for r in read_fact_rows(ws, "PROD-API-F-0002")] == ["MAX_BATCH_BYTES"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_retirement_that_strands_a_claim(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    change_source_file(ws, LEGACY_PATH, None)
    ws.run_json("check --repo app --commit c2", role="judge")
    retirement: dict[str, object] = {
        "code": "PROD-PY-F-0001",
        "prevState": "fresh",
        "reason": "Deleted in source.",
        "replacedBy": None,
        "unboundClaims": [],
        "prevSurface": "py",
        "prevKind": "endpoint",
        "prevSummary": "",
        "prevPins": [],
        "prevFlag": None,
        "prevLeafKey": "",
        "prevSectionKey": "sec-limits",
        "prevInternalExecution": False,
        "prevClaims": [],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", retired=[retirement])

    if entry == "verify":
        assert "CLM-003" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "claim-stranded", "CLM-003") is not None:
        assert all(leaf["code"] != "PROD-PY-F-0001" for leaf in read_codes_file(ws)["retiredLeaves"])
        assert docsmap_piece_for_claim(ws, "CLM-003")["facts"] == ["PROD-PY-F-0001"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_new_binding_on_an_existing_pieces_text(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    binding = _binding("CLM-005", 7, CLM_001_TEXT, ["PROD-API-F-0001"], why="A second claim on the same sentence.")
    assert binding["existedBeforeRun"] is False
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "new-on-existing-text", "CLM-005") is not None:
        assert [p["claimCodes"] for p in docsmap_pieces(ws) if p["lines"] == [7, 7]] == [["CLM-001"]]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_dispute_with_an_extra_new_binding_on_the_same_line(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    extra = _binding("CLM-005", 9, LIMIT_SENTENCE_5MB, ["PROD-API-F-0002"], why="A fresh twin of the sentence.")
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        updating=[_limit_update(NEW_LIMITS.strip(), [])],
        bindings=[_unchanged_limit_rebinding(), extra],
        contradicted_claims=[],
        exceptions=[exception("claim-unchanged", "CLM-002", "The sentence still holds.")],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "new-on-existing-text", "CLM-005") is not None:
        assert [p["claimCodes"] for p in docsmap_pieces(ws) if p["lines"] == [9, 9]] == [["CLM-002"]]
        assert docsmap_piece_for_claim(ws, "CLM-002")["state"] == "fresh"


def test_two_runs_updating_the_same_stale_fact_settle_with_the_second_update_skipped(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patches = [change_source_file(ws, LIMITS_PATH, NEW_LIMITS), add_source_file(ws, LINKS_PATH, LINKS_PY)]
    patch_path = write_patch(ws, "merged.patch", *patches)
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    summary_a = "Caps default batch payload size at 12 MB, per run A."
    form_a = write_staged_form(
        tmp_path / "run-a.json",
        run_id="run-a",
        updating=[{**_limit_update(NEW_LIMITS.strip(), []), "summary": summary_a}],
    )
    _verify_ok(ws, "run-a", form_a)

    sentence = "Large batches are split before upload."
    line = append_docs(ws, sentence)
    form_b = write_staged_form(
        tmp_path / "run-b.json",
        run_id="run-b",
        updating=[{**_limit_update(NEW_LIMITS.strip(), []), "summary": "Run B's summary."}],
        proposed=[_links_proposal("PROD-API-F-0011")],
        bindings=[_binding("CLM-005", line, sentence, ["PROD-API-F-0002"], why="States the cap.")],
    )
    _verify_ok(ws, "run-b", form_b)

    _settle_json(ws, "run-a", form_a)
    settled_b = _settle_json(ws, "run-b", form_b)
    assert settled_b["skipped"] == [skip_entry("not-invalidated", "PROD-API-F-0002")]
    assert read_fact_rows(ws, "PROD-API-F-0002")[0]["claim"] == summary_a
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled_b["facts"]
    piece = docsmap_piece_at(ws, line)
    assert piece["state"] == "stale" and piece["facts"] == ["PROD-API-F-0002"]


# --- Settle takes claim text and lines from the merged page ---


def _sandbox_bound_sentence_form(tmp_path: Path) -> Path:
    sandbox = given_workspace(tmp_path / "sandbox")
    line = append_docs(sandbox, VALIDATION_SENTENCE)
    sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--line", str(line), "--codes", "PROD-API-F-0001", "--why", "Restates validation."],
        role="writer",
        run_id="run-s",
    )
    form = tmp_path / "run-s.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-s")
    return form


def test_settle_takes_claim_lines_from_the_merged_page(tmp_path: Path) -> None:
    form = _sandbox_bound_sentence_form(tmp_path)
    server = given_workspace(tmp_path / "server")
    append_docs(server, "A reviewer added this note.")
    assert append_docs(server, VALIDATION_SENTENCE) == 17

    _settle_json(server, "run-s", form)
    piece = docsmap_piece_with_text(server, VALIDATION_SENTENCE)
    assert piece["lines"] == [17, 17] and piece["facts"] == ["PROD-API-F-0001"]


def test_settle_marks_a_claim_a_reviewer_rewrote_as_unverified(tmp_path: Path) -> None:
    form = _sandbox_bound_sentence_form(tmp_path)
    server = given_workspace(tmp_path / "server")
    edited = "Every batch item is checked before ingestion."
    assert append_docs(server, edited) == 15

    _settle_json(server, "run-s", form)
    piece = docsmap_piece_at(server, 15)
    assert piece["state"] == "unverified_human" and piece["text"] == edited


def test_settle_closed_applies_nothing_and_needs_no_checkout(tmp_path: Path) -> None:
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011")])
    server = with_env(given_workspace(tmp_path / "server"), {"SOURCE_REPO_DIR": str(tmp_path / "nowhere")})
    before = register_snapshot(server)

    closed = _settle_json(server, "run-f", form, outcome="--closed")
    assert closed["facts"] == [] and closed["claims"] == [] and closed["codeReferencedHash"] is None
    assert register_snapshot(server) == before
    assert read_codes_file(server)["settledRuns"]["run-f"]["outcome"] == "closed"


# --- Server assigns codes ---


def test_settle_assigns_the_next_free_code_to_a_placeholder(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0500")])

    settled = _settle_json(ws, "run-f", form)
    assert settled["remapped"] == [{"placeholder": "PROD-API-F-0500", "code": "PROD-API-F-0011"}]
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled["facts"]
    assert [r["path"] for r in read_fact_rows(ws, "PROD-API-F-0011")] == [LINKS_PATH]
    assert read_fact_rows(ws, "PROD-API-F-0500") == []
    codes = read_codes_file(ws)
    assert "PROD-API-F-0500" not in codes["leaves"]
    assert all(leaf["code"] != "PROD-API-F-0500" for leaf in codes["retiredLeaves"])


def _sandbox_run(tmp_path: Path, name: str, *, path: str, content: str, pin: str, quote: str, sentence: str) -> Path:
    sandbox = given_workspace(tmp_path / name)
    patch = add_source_file(sandbox, path, content)
    sandbox = with_env(sandbox, {"FACTS_DIFF": str(write_patch(sandbox, f"{name}.patch", patch))})
    run_id = f"run-{name}"
    proposed = sandbox.run_json(propose_args(pin=pin, quote=quote), role="writer", run_id=run_id)
    assert proposed["code"] == "PROD-API-F-0011"
    line = append_docs(sandbox, sentence)
    bound = sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--line", str(line), "--codes", "PROD-API-F-0011", "--why", f"Describes {name}."],
        role="writer",
        run_id=run_id,
    )
    assert bound["claimId"] == "CLM-005"
    form = tmp_path / f"{run_id}.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id=run_id)
    return form


def _two_sandbox_forms(tmp_path: Path) -> tuple[Path, Path]:
    form_a = _sandbox_run(
        tmp_path, "a", path=LINKS_PATH, content=LINKS_PY, pin=LINKS_PIN, quote=LINKS_QUOTE, sentence=LINKS_SENTENCE
    )
    form_b = _sandbox_run(
        tmp_path,
        "b",
        path=EXPORTS_PATH,
        content=EXPORTS_PY,
        pin=EXPORTS_PIN,
        quote=EXPORTS_QUOTE,
        sentence=EXPORTS_SENTENCE,
    )
    return form_a, form_b


def _server_with_both_changes(tmp_path: Path, *, merged_b: bool = True) -> SampleWorkspace:
    server = given_workspace(tmp_path / "server")
    patches = [add_source_file(server, LINKS_PATH, LINKS_PY), add_source_file(server, EXPORTS_PATH, EXPORTS_PY)]
    assert append_docs(server, LINKS_SENTENCE) == 15
    if merged_b:
        assert append_docs(server, EXPORTS_SENTENCE) == 17
    return with_env(server, {"FACTS_DIFF": str(write_patch(server, "merged.patch", *patches))})


def test_two_runs_from_the_same_base_settle_with_distinct_codes_and_claims(tmp_path: Path) -> None:
    form_a, form_b = _two_sandbox_forms(tmp_path)
    server = _server_with_both_changes(tmp_path)

    settled_a = _settle_json(server, "run-a", form_a)
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled_a["facts"]
    assert settled_a["remapped"] == [] and settled_a["remappedClaims"] == []

    settled_b = _settle_json(server, "run-b", form_b)
    assert {"code": "PROD-API-F-0012", "from": "proposed", "to": "fresh"} in settled_b["facts"]
    assert settled_b["remapped"] == [{"placeholder": "PROD-API-F-0011", "code": "PROD-API-F-0012"}]
    assert settled_b["remappedClaims"] == [{"placeholder": "CLM-005", "claimId": "CLM-006"}]
    assert [r["path"] for r in read_fact_rows(server, "PROD-API-F-0011")] == [LINKS_PATH]
    assert [r["path"] for r in read_fact_rows(server, "PROD-API-F-0012")] == [EXPORTS_PATH]

    piece_a = docsmap_piece_with_text(server, LINKS_SENTENCE)
    piece_b = docsmap_piece_with_text(server, EXPORTS_SENTENCE)
    assert piece_a["facts"] == ["PROD-API-F-0011"] and piece_a["lines"] == [15, 15]
    assert piece_b["facts"] == ["PROD-API-F-0012"] and piece_b["lines"] == [17, 17]
    assert piece_a["state"] == piece_b["state"] == "fresh"
    assert piece_a["claimCodes"] == ["CLM-005"] and piece_b["claimCodes"] == ["CLM-006"]


def test_closing_a_run_keeps_another_runs_fact_with_the_same_placeholder(tmp_path: Path) -> None:
    form_a, form_b = _two_sandbox_forms(tmp_path)
    # Run B's pull request closed unmerged, so its sentence never reached the merged page.
    server = _server_with_both_changes(tmp_path, merged_b=False)

    _settle_json(server, "run-a", form_a)
    before_close = register_snapshot(server)
    closed = _settle_json(server, "run-b", form_b, outcome="--closed")
    assert closed["facts"] == [] and closed["claims"] == [] and closed["codeReferencedHash"] is None
    assert register_snapshot(server) == before_close
    assert read_codes_file(server)["settledRuns"]["run-b"]["outcome"] == "closed"

    [row] = read_fact_rows(server, "PROD-API-F-0011")
    assert row["path"] == LINKS_PATH and row.get("state", "fresh") == "fresh"
    assert all(leaf["code"] != "PROD-API-F-0011" for leaf in read_codes_file(server)["retiredLeaves"])
    piece_a = docsmap_piece_with_text(server, LINKS_SENTENCE)
    assert piece_a["state"] == "fresh" and piece_a["facts"] == ["PROD-API-F-0011"]


def test_settle_remap_rewrites_replaced_by_on_retirements(tmp_path: Path) -> None:
    sandbox = given_workspace(tmp_path / "sandbox")
    change_source_file(sandbox, LEGACY_PATH, None)
    sandbox.run_json("check --repo app --commit c2", role="judge")
    sandbox = given_new_code(sandbox)
    assert sandbox.run_json(propose_args(), role="writer", run_id="run-r")["code"] == "PROD-API-F-0011"
    sandbox.run_json(
        ["retire", "PROD-PY-F-0001", "--replaced-by", "PROD-API-F-0011", "--reason", "Replaced by trace links."],
        role="writer",
        run_id="run-r",
    )
    sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--codes", "PROD-API-F-0011", "--why", "Points at trace links."],
        role="writer",
        run_id="run-r",
    )
    contest(sandbox, "claim-unchanged", "CLM-003", "The sentence holds for the replacement.", run_id="run-r")
    form = tmp_path / "run-r.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-r")
    # Force a remap: the form now asks for an out-of-sequence placeholder everywhere it names the new fact.
    form.write_text(form.read_text().replace("PROD-API-F-0011", "PROD-API-F-0500"))
    assert json.loads(form.read_text())["staged"]["retired"][0]["replacedBy"] == "PROD-API-F-0500"

    server = given_workspace(tmp_path / "server")
    change_source_file(server, LEGACY_PATH, None)
    server.run_json("check --repo app --commit c2", role="judge")
    server = given_new_code(server)

    settled = _settle_json(server, "run-r", form)
    assert settled["remapped"] == [{"placeholder": "PROD-API-F-0500", "code": "PROD-API-F-0011"}]
    tombstone = next(leaf for leaf in read_codes_file(server)["retiredLeaves"] if leaf["code"] == "PROD-PY-F-0001")
    assert tombstone["to"] == ["PROD-API-F-0011"]
    assert docsmap_piece_for_claim(server, "CLM-003")["facts"] == ["PROD-API-F-0011"]


def test_settle_drops_a_removed_claim_from_the_docsmap(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        removed_claims=[{"claimId": "CLM-002", "why": "The limit sentence moved to the limits page."}],
    )

    settled = _settle_json(ws, "run-f", form)
    assert settled["removedClaims"] == ["CLM-002"]
    assert all("CLM-002" not in p["claimCodes"] for p in docsmap_pieces(ws))


@pytest.mark.parametrize(
    "tweaked",
    [
        "Batch requests  support payloads up to 5 MB by default.",
        "Batch requests support payloads up to 5 MB by default!",
    ],
    ids=["whitespace", "punctuation"],
)
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_treats_whitespace_or_punctuation_edits_as_unchanged_text(
    tmp_path: Path, entry: str, tweaked: str
) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, tweaked)
    binding = _binding(
        "CLM-002",
        9,
        tweaked,
        ["PROD-API-F-0002"],
        why="Formatting edit.",
        prev_state="fresh",
        prev_codes=(),
        existed=True,
    )
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        updating=[_limit_update(NEW_LIMITS.strip(), [])],
        bindings=[binding],
        contradicted_claims=[],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "claim-unchanged", "CLM-002") is not None:
        assert docsmap_piece_for_claim(ws, "CLM-002")["state"] == "contradicted"


@pytest.mark.parametrize("kind", ["removal", "exception"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_blank_reason_on_removal_or_exception(tmp_path: Path, entry: str, kind: str) -> None:
    ws = given_workspace(tmp_path)
    if kind == "removal":
        replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")
        form = write_staged_form(
            tmp_path / "forged.json", run_id="run-f", removed_claims=[{"claimId": "CLM-002", "why": "   "}]
        )
        settled = refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "reason-required", "CLM-002")
        if settled is not None:
            assert settled["removedClaims"] == []
            assert docsmap_piece_for_claim(ws, "CLM-002")["state"] == "fresh"
    else:
        binding = {
            **_binding(
                "CLM-001", 7, CLM_001_TEXT, [], why="Framing.", prev_state="structural", prev_codes=(), existed=True
            ),
            "structural": True,
        }
        form = write_staged_form(
            tmp_path / "forged.json",
            run_id="run-f",
            bindings=[binding],
            exceptions=[exception("structural-over-facts", "CLM-001", "   ")],
        )
        settled = refused_at_verify_skipped_at_settle(
            ws,
            entry,
            "run-f",
            form,
            "reason-required",
            "CLM-001",
            also_skipped=[skip_entry("structural-over-facts", "CLM-001")],
        )
        if settled is not None:
            assert read_codes_file(ws).get("exceptions", []) == []
            piece = docsmap_piece_for_claim(ws, "CLM-001")
            assert piece["state"] == "fresh" and piece["facts"] == ["PROD-API-F-0001"]
