"""Rules for server-side roles, forged-form fact validation, and `verify` docs-change checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from .conftest import (
    COUNT_ITEMS_QUOTE,
    COUNT_ITEMS_RS,
    EXPORTS_PATH,
    EXPORTS_PY,
    EXPORTS_SYMBOL,
    HAS_ITEMS_RS,
    LINKS_PATH,
    LINKS_PY,
    LINKS_QUOTE,
    LINKS_SYMBOL,
    OVERVIEW_PAGE,
    REPEATED_LINE,
    SampleWorkspace,
    add_second_pin,
    add_source_file,
    advance_docs_base,
    append_docs,
    append_to_source_file,
    assert_refused,
    change_source_file,
    docsmap_piece_at,
    docsmap_piece_for_claim,
    docsmap_pieces,
    exception,
    git_commit_docs,
    given_new_code,
    given_workspace,
    pin_dict,
    propose_args,
    read_codes_file,
    read_fact_rows,
    refused_at_verify_skipped_at_settle,
    replace_docs_text,
    set_fact_port,
    with_env,
    without_env,
    write_patch,
    write_staged_form,
)

OTHER_DOCS_PAGES = {
    "shared-snippet": "contents/docs/_snippets/batch.mdx",
    "other-product": "contents/docs/alerts/overview.mdx",
    "prefix-sibling": "contents/docs/sample-product-evil/x.mdx",
}
CLM_001_TEXT = "The service validates `$batch_item` properties before ingestion."
GUARD_PATH = "src/ingest/batch_guard.rs"
GUARD_RS = "pub fn guard_batch(payload: &[u8]) -> bool {\n    payload.len() <= 64\n}\n"
LIMITS_PATH = "src/ingest/limits.rs"
NEW_LIMITS = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
VALIDATOR_PATH = "src/ingest/validator.rs"
VALIDATE_QUOTE = 'let event_tag = "$batch_item";'
VALIDATOR_RS = (
    "pub fn validate_batch(payload: &[u8]) -> bool {\n"
    '    let event_tag = "$batch_item";\n'
    "    !payload.is_empty() && !event_tag.is_empty()\n"
    "}\n"
)
LEGACY_PATH = "products/sample_product/backend/legacy_sync.py"
LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
VALIDATION_SENTENCE = "Every batch item is validated before ingestion."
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


def _links_proposal(code: str, quote: str = LINKS_QUOTE) -> dict[str, object]:
    return _proposal(code, path=LINKS_PATH, symbol=LINKS_SYMBOL, quote=quote, text=LINKS_PY)


def _real_quote(code: str, path: str, quote: str) -> dict[str, object]:
    return {"code": code, "repo": "app", "path": path, "quote": quote}


# --- Role ---

WRITING_COMMANDS = [
    ["check", "--repo", "app", "--commit", "c2"],
    ["judge", "CLM-001", "--contradicted", "--reason", "Unattended."],
    ["groom", "CLM-004", "--clear", "--reason", "Unattended."],
    ["propose", "--run", "r1", *propose_args()[1:]],
    ["edit", "PROD-API-F-0002", "--run", "r1", "--summary", "Unattended."],
    ["retire", "PROD-PY-F-0001", "--run", "r1", "--reason", "Unattended."],
    ["bind", OVERVIEW_PAGE, "--run", "r1", "--claim", "CLM-001", "--codes", "PROD-API-F-0001", "--why", "x"],
    ["export", "--run", "r1", "--out", "staged.json"],
    ["settle", "r1", "--pr", "1", "--merged", "--staged", "staged.json"],
    ["verify", "r1", "--staged", "staged.json"],
    ["contest", "not-new", "--target", "app:src/ingest/validator.rs#validate_batch", "--why", "x", "--run", "r1"],
]


@pytest.mark.parametrize("argv", WRITING_COMMANDS, ids=[a[0] for a in WRITING_COMMANDS])
def test_writing_commands_refuse_to_run_unattended(tmp_path: Path, argv: list[str]) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    assert "FACTS_STAGE" not in ws.env

    assert_refused(ws.run(argv), "role-required")


def test_query_and_impact_still_run_with_no_role(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)

    assert ws.run_json("query SessionQueryRunner")["matches"][0]["code"] == "PROD-API-F-0003"
    assert ws.run_json("impact PROD-API-F-0002")["pages"][0]["claims"][0]["claimId"] == "CLM-002"


@pytest.mark.parametrize("role", ["writer", "judge"])
def test_only_the_server_may_run_verify(tmp_path: Path, role: str) -> None:
    ws = given_workspace(tmp_path)
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")
    _verify_ok(ws, "run-f", form)

    assert_refused(ws.run(["verify", "run-f", "--staged", str(form)], role=role), "role-not-permitted")


def test_verify_accepts_a_valid_form(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011")])

    _verify_ok(ws, "run-f", form)
    assert read_fact_rows(ws, "PROD-API-F-0011") == []


# --- The server's check of fact changes in a forged form ---


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_matches_added_lines_by_position_not_by_text(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    patch = append_to_source_file(ws, VALIDATOR_PATH, HAS_ITEMS_RS)
    ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", patch))})
    quote = REPEATED_LINE.strip()
    new_body = HAS_ITEMS_RS.lstrip("\n")
    old_symbol = _proposal(
        "PROD-API-F-0011", path=VALIDATOR_PATH, symbol="validate_batch", quote=quote, text=VALIDATOR_RS
    )
    new_symbol = _proposal("PROD-API-F-0011", path=VALIDATOR_PATH, symbol="has_batch_items", quote=quote, text=new_body)
    refused = write_staged_form(tmp_path / "old.json", run_id="run-old", proposed=[old_symbol])
    accepted = write_staged_form(tmp_path / "new.json", run_id="run-new", proposed=[new_symbol])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-old", refused, "not-new", "PROD-API-F-0011") is not None:
        assert read_fact_rows(ws, "PROD-API-F-0011") == []
    if entry == "verify":
        _verify_ok(ws, "run-new", accepted)
    else:
        settled = _settle_json(ws, "run-new", accepted)
        assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled["facts"]
        assert [r["symbol"] for r in read_fact_rows(ws, "PROD-API-F-0011")] == ["has_batch_items"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_update_moving_a_fact_onto_unchanged_code(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    moved_pin = pin_dict(path=VALIDATOR_PATH, symbol="validate_batch", quote="!payload.is_empty()", text=VALIDATOR_RS)
    update = {
        **_limit_update(NEW_LIMITS.strip(), []),
        "summary": "Rejects empty batches.",
        "prevPins": [moved_pin],
        "pins": [moved_pin],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "moves-fact", "PROD-API-F-0002") is not None:
        assert [r["symbol"] for r in read_fact_rows(ws, "PROD-API-F-0002")] == ["MAX_BATCH_BYTES"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_repinning_a_fact_with_a_gone_pin_onto_unchanged_code(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / GUARD_PATH).write_text(GUARD_RS)
    add_second_pin(
        ws, "PROD-API-F-0001", path=GUARD_PATH, symbol="guard_batch", quote="payload.len() <= 64", slice_text=GUARD_RS
    )
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, GUARD_PATH, None))
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0001"]
    legacy = (ws.source_dir / LEGACY_PATH).read_text()
    new_pins = [
        pin_dict(path=VALIDATOR_PATH, symbol="validate_batch", quote=VALIDATE_QUOTE, text=VALIDATOR_RS),
        pin_dict(path=LEGACY_PATH, symbol="list_legacy_syncs", quote='return [f"sync-{team_id}"]', text=legacy),
    ]
    update = {
        "code": "PROD-API-F-0001",
        "prevState": "fresh",
        "prevSummary": "",
        "prevPins": new_pins,
        "summary": "Validates $batch_item properties before ingestion.",
        "pins": new_pins,
        "affectedClaims": [],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "not-new", "PROD-API-F-0001") is not None:
        assert "list_legacy_syncs" not in [r["symbol"] for r in read_fact_rows(ws, "PROD-API-F-0001")]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_update_adding_a_new_pin_without_a_diff(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / GUARD_PATH).write_text(GUARD_RS)
    add_second_pin(
        ws, "PROD-API-F-0001", path=GUARD_PATH, symbol="guard_batch", quote="payload.len() <= 64", slice_text=GUARD_RS
    )
    patch_path = write_patch(
        ws,
        "change.patch",
        change_source_file(ws, GUARD_PATH, None),
        append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS),
    )
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0001"]
    assert "FACTS_DIFF" not in ws.env
    new_pins = [
        pin_dict(path=VALIDATOR_PATH, symbol="validate_batch", quote=VALIDATE_QUOTE, text=VALIDATOR_RS),
        pin_dict(
            path=VALIDATOR_PATH,
            symbol="count_batch_items",
            quote=COUNT_ITEMS_QUOTE,
            text=COUNT_ITEMS_RS.lstrip("\n"),
        ),
    ]
    update = {
        "code": "PROD-API-F-0001",
        "prevState": "fresh",
        "prevSummary": "",
        "prevPins": new_pins,
        "summary": "Validates and counts batch items.",
        "pins": new_pins,
        "affectedClaims": [],
    }
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", updating=[update])

    assert_refused(_server_check(ws, entry, "run-f", form), "diff-required")


@pytest.mark.parametrize("with_diff", [True, False], ids=["with-diff", "no-diff"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_update_to_a_fact_the_change_did_not_invalidate(
    tmp_path: Path, entry: str, with_diff: bool
) -> None:
    ws = given_workspace(tmp_path)
    if with_diff:
        ws = given_new_code(ws)
    pin = pin_dict(path=VALIDATOR_PATH, symbol="validate_batch", quote=VALIDATE_QUOTE, text=VALIDATOR_RS)
    update = {
        "code": "PROD-API-F-0001",
        "prevState": "stale",
        "prevSummary": "",
        "prevPins": [],
        "summary": "Rejects empty batch payloads.",
        "pins": [pin],
        "affectedClaims": [],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "not-invalidated", "PROD-API-F-0001") is not None:
        [row] = read_fact_rows(ws, "PROD-API-F-0001")
        assert row["claim"] == "Validates $batch_item properties before ingestion." and "state" not in row


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_update_whose_pinned_quote_is_not_in_the_code(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        updating=[_limit_update("pub const MAX_BATCH_BYTES: usize = 99_000_000;", [])],
        verified_quotes=[_real_quote("PROD-API-F-0002", LIMITS_PATH, NEW_LIMITS.strip())],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "quote-in-symbol", "PROD-API-F-0002") is not None:
        [row] = read_fact_rows(ws, "PROD-API-F-0002")
        assert row["claim"] == "Caps default batch payload size at 5 MB." and row["state"] == "stale"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_proposal_whose_pinned_quote_is_not_in_the_code(tmp_path: Path, entry: str) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        proposed=[_links_proposal("PROD-API-F-0011", quote="def resolve_trace_link(span: int) -> int:")],
        verified_quotes=[_real_quote("PROD-API-F-0011", LINKS_PATH, LINKS_QUOTE)],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "quote-in-symbol", "PROD-API-F-0011") is not None:
        assert read_fact_rows(ws, "PROD-API-F-0011") == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_proposal_for_unchanged_code(tmp_path: Path, entry: str) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    proposal = _proposal(
        "PROD-API-F-0011", path=VALIDATOR_PATH, symbol="validate_batch", quote="!payload.is_empty()", text=VALIDATOR_RS
    )
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", proposed=[proposal])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "not-new", "PROD-API-F-0011") is not None:
        assert read_fact_rows(ws, "PROD-API-F-0011") == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_proposal_with_no_change_to_check_it_against(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    add_source_file(ws, LINKS_PATH, LINKS_PY)
    assert "FACTS_DIFF" not in ws.env
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011")])

    assert_refused(_server_check(ws, entry, "run-f", form), "diff-required")


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_fails_closed_without_a_server_checkout(tmp_path: Path, entry: str) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011")])
    ws = with_env(ws, {"SOURCE_REPO_DIR": str(tmp_path / "nowhere")})

    assert_refused(_server_check(ws, entry, "run-f", form), "source-present")


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_proposal_copying_a_live_fact(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    # The quoted line is itself added by the diff (its indentation changed), so the copy is the only defect.
    changed = VALIDATOR_RS.replace(f"    {VALIDATE_QUOTE}", f"        {VALIDATE_QUOTE}")
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, changed))
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    proposal = _proposal(
        "PROD-API-F-0011", path=VALIDATOR_PATH, symbol="validate_batch", quote=VALIDATE_QUOTE, text=changed
    )
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", proposed=[proposal])

    if entry == "verify":
        assert "PROD-API-F-0001" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "duplicate", "PROD-API-F-0011") is not None:
        assert read_fact_rows(ws, "PROD-API-F-0011") == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_retiring_a_symbol_that_is_present(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    # The register says gone, but the symbol came back, so the source is the only thing that refuses it.
    legacy = (ws.source_dir / LEGACY_PATH).read_text()
    change_source_file(ws, LEGACY_PATH, None)
    ws.run_json("check --repo app --commit c2", role="judge")
    change_source_file(ws, LEGACY_PATH, legacy)
    retirement: dict[str, object] = {
        "code": "PROD-PY-F-0001",
        "prevState": "gone",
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
    # CLM-003 is re-bound to another fact, so the retirement strands nothing.
    rebind = _binding(
        "CLM-003",
        11,
        "Configure legacy syncs from the Syncs endpoint.",
        ["PROD-API-F-0001"],
        why="Cites validation instead.",
        prev_state="fresh",
        prev_codes=(),
        existed=True,
    )
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        retired=[retirement],
        bindings=[rebind],
        exceptions=[exception("claim-unchanged", "CLM-003", "The sentence holds for validation too.")],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "still-supported", "PROD-PY-F-0001") is not None:
        assert read_fact_rows(ws, "PROD-PY-F-0001") != []
        assert all(leaf["code"] != "PROD-PY-F-0001" for leaf in read_codes_file(ws)["retiredLeaves"])


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_contradicted_claim_left_unbound(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        updating=[_limit_update(NEW_LIMITS.strip(), [])],
        contradicted_claims=[],
    )

    if entry == "verify":
        assert "CLM-002" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "claim-unresolved", "CLM-002") is not None:
        assert docsmap_piece_for_claim(ws, "CLM-002")["state"] == "contradicted"


@pytest.mark.parametrize("why", ["   ", None], ids=["blank", "missing"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_binding_with_no_reason(tmp_path: Path, entry: str, why: str | None) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        bindings=[_binding("CLM-005", line, VALIDATION_SENTENCE, ["PROD-API-F-0001"], why=why)],
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "reason-required", "CLM-005") is not None:
        assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_binding_to_a_stale_fact_the_form_does_not_update(tmp_path: Path, entry: str) -> None:
    # No server diff, so the stale fact is not also unhandled.
    ws = _drift_limit_and_check(given_workspace(tmp_path), server_diff=False)
    # A new sentence, so no claim is kept unchanged and the stale citation is the only defect.
    line = append_docs(ws, "Large batches are split before upload.")
    binding = _binding("CLM-005", line, "Large batches are split before upload.", ["PROD-API-F-0002"], why="Cap.")
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unreconciled-fact", "CLM-005") is not None:
        assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_unhandled_stale_fact_in_its_own_diff(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    # The form comes from a sandbox that had no diff, so it never saw the stale fact.
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    if entry == "verify":
        assert "PROD-API-F-0002" in _server_check(ws, entry, "run-f", form).stderr
    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unhandled-fact", "PROD-API-F-0002") is not None:
        assert read_fact_rows(ws, "PROD-API-F-0002")[0]["state"] == "stale"


# --- The server's check of the docs change, at verify ---


def test_verify_measures_from_the_base_sha_not_the_docs_head(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    git_commit_docs(ws, "Commit the sentence so it is no longer a working-tree change.")
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


@pytest.mark.parametrize("where", ["shared-snippet", "other-product", "prefix-sibling"])
def test_verify_refuses_docs_text_beyond_the_products_docs_roots(tmp_path: Path, where: str) -> None:
    ws = given_workspace(tmp_path)
    page = OTHER_DOCS_PAGES[where]
    if where == "other-product":
        (ws.docs_dir / page).parent.mkdir(parents=True, exist_ok=True)
        (ws.docs_dir / page).write_text("---\ntitle: Alerts\n---\n\nAlerts fire on failed syncs.\n")
        ws = advance_docs_base(ws, "Add the alerts page to the base.")
        replace_docs_text(ws, "Alerts fire on failed syncs.", "Alerts fire on every failed sync.", page=page)
    else:
        (ws.docs_dir / page).parent.mkdir(parents=True, exist_ok=True)
        (ws.docs_dir / page).write_text("Batches are capped by size.\n")
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "outside-roots")
    assert page in res.stderr


def test_verify_refuses_new_text_bound_only_to_a_prose_reference(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    binding = {**_binding("CLM-005", line, VALIDATION_SENTENCE, [], why="Points at the spec."), "proseRef": "spec#x"}
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding])

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "no-fact")
    assert "CLM-005" in res.stderr


def test_verify_needs_an_explicit_docs_base(tmp_path: Path) -> None:
    ws = without_env(given_workspace(tmp_path), "FACTS_DOCS_BASE")
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    assert_refused(ws.run(["verify", "run-f", "--staged", str(form)], role="server"), "docs-base-present")


def test_verify_refuses_docs_text_the_form_does_not_attribute(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_verify_refuses_a_binding_whose_text_is_not_the_page_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, "Every batch item is checked twice before ingestion.")
    binding = _binding("CLM-005", line, VALIDATION_SENTENCE, ["PROD-API-F-0001"], why="Restates validation.")
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding])

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "binding-text-on-page")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


def test_verify_refuses_a_deleted_claim_with_no_removal(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    replace_docs_text(ws, LIMIT_SENTENCE_5MB + "\n\n", "")
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "unattributed-text")
    assert "CLM-002" in res.stderr


def test_verify_refuses_an_ignored_contradicted_claim_in_the_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch = change_source_file(ws, VALIDATOR_PATH, VALIDATOR_RS.replace("!payload.is_empty()", "payload.len() >= 1"))
    patch_path = write_patch(ws, "change.patch", patch)
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["recheck"]] == ["PROD-API-F-0001"]
    ws.run_json("judge CLM-001 --contradicted --reason 'Empty check behaviour changed.'", role="judge")
    form = write_staged_form(tmp_path / "empty.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "claim-unresolved")
    assert "CLM-001" in res.stderr
    assert "unhandled-fact" not in res.stderr


def test_verify_checks_binding_text_at_its_own_piece_not_anywhere_on_page(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    sent_a = "First new sentence about batch validation."
    sent_b = "Second new sentence about batch validation."
    line_a = append_docs(ws, sent_a)
    line_b = append_docs(ws, sent_b)
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        bindings=[
            _binding("CLM-005", line_a, sent_a, ["PROD-API-F-0001"], why="First sentence."),
            _binding("CLM-006", line_b, sent_a, ["PROD-API-F-0001"], why="Wrong piece text."),
        ],
    )

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "binding-text-on-page")
    assert f"{OVERVIEW_PAGE}:{line_b}" in res.stderr


@pytest.mark.parametrize("kind", ["code-block", "table-row"])
def test_verify_refuses_an_unattributed_code_block_or_table_row(tmp_path: Path, kind: str) -> None:
    ws = given_workspace(tmp_path)
    if kind == "code-block":
        line = append_docs(ws, "```python\nclient.flush()\n```")
    else:
        append_docs(ws, "| Limit | Value |\n| --- | --- |\n| Existing | 1 |")
        ws = advance_docs_base(ws, "Add base table.")
        page_path = ws.docs_dir / OVERVIEW_PAGE
        old = page_path.read_text(encoding="utf-8")
        page_path.write_text(old + "| Max batch | 5 MB |\n", encoding="utf-8")
        line = len(old.splitlines()) + 1
    form = write_staged_form(tmp_path / "form.json", run_id="run-f")

    res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    assert_refused(res, "unattributed-text")
    assert f"{OVERVIEW_PAGE}:{line}" in res.stderr


@pytest.mark.parametrize("kind", ["proposed", "updating"])
@pytest.mark.parametrize(
    "bad_port",
    [
        {"kind": "event", "direction": "unknown", "key": "$sample_event"},
        {"kind": "", "direction": "emit", "key": "$sample_event"},
        {"kind": "   ", "direction": "emit", "key": "$sample_event"},
        {"kind": "event", "direction": "emit", "key": ""},
        {"kind": "event", "direction": "emit", "key": "   "},
    ],
    ids=["invalid-direction", "empty-kind", "whitespace-kind", "empty-key", "whitespace-key"],
)
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_malformed_port_in_staged_form(
    tmp_path: Path, entry: str, bad_port: dict[str, str], kind: str
) -> None:
    if kind == "proposed":
        ws = given_new_code(given_workspace(tmp_path))
        proposal = {**_links_proposal("PROD-API-F-0011"), "ports": [bad_port]}
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", proposed=[proposal])
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "port-format", "PROD-API-F-0011") is not None:
            assert read_fact_rows(ws, "PROD-API-F-0011") == []
    else:
        ws = _drift_limit_and_check(given_workspace(tmp_path))
        set_fact_port(ws, "PROD-API-F-0002", kind="store", direction="write", key="cfg:existing")
        update = {**_limit_update(NEW_LIMITS.strip(), []), "ports": [bad_port]}
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "port-format", "PROD-API-F-0002") is not None:
            [row] = read_fact_rows(ws, "PROD-API-F-0002")
            assert row["claim"] == "Caps default batch payload size at 5 MB." and row["state"] == "stale"
            assert (row["port_kind"], row["port_dir"], row["port_key"]) == ("store", "write", "cfg:existing")


@pytest.mark.parametrize("kind", ["updating", "retired", "binding"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_unknown_fact_in_staged_form(tmp_path: Path, entry: str, kind: str) -> None:
    ws = given_workspace(tmp_path)
    if kind == "updating":
        update = {
            "code": "PROD-API-F-9999",
            "prevState": "fresh",
            "prevSummary": "",
            "prevPins": [],
            "summary": "Validates batch items.",
            "pins": [pin_dict(path=VALIDATOR_PATH, symbol="validate_batch", quote=VALIDATE_QUOTE, text=VALIDATOR_RS)],
            "affectedClaims": [],
        }
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[update])
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unknown-fact", "PROD-API-F-9999") is not None:
            assert read_fact_rows(ws, "PROD-API-F-9999") == []
    elif kind == "retired":
        retirement: dict[str, object] = {
            "code": "PROD-API-F-9999",
            "prevState": "gone",
            "reason": "Never existed.",
            "replacedBy": None,
            "unboundClaims": [],
            "prevSurface": "api",
            "prevKind": "fact",
            "prevSummary": "",
            "prevPins": [],
            "prevFlag": None,
            "prevLeafKey": "",
            "prevSectionKey": "sec-limits",
            "prevInternalExecution": False,
            "prevClaims": [],
        }
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", retired=[retirement])
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unknown-fact", "PROD-API-F-9999") is not None:
            assert all(leaf["code"] != "PROD-API-F-9999" for leaf in read_codes_file(ws)["retiredLeaves"])
    else:
        line = append_docs(ws, VALIDATION_SENTENCE)
        binding = _binding("CLM-005", line, VALIDATION_SENTENCE, ["PROD-API-F-9999"], why="Cites unknown fact.")
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unknown-fact", "CLM-005") is not None:
            assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("defect", ["quote-in-symbol", "not-new", "still-supported"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_second_pin_for_quote_newness_and_support(tmp_path: Path, entry: str, defect: str) -> None:
    ws = given_workspace(tmp_path)
    if defect == "still-supported":
        (ws.source_dir / GUARD_PATH).write_text(GUARD_RS)
        add_second_pin(
            ws,
            "PROD-API-F-0001",
            path=GUARD_PATH,
            symbol="guard_batch",
            quote="payload.len() <= 64",
            slice_text=GUARD_RS,
            first=False,
        )
        patch_path = write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, None))
        ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
        retirement: dict[str, object] = {
            "code": "PROD-API-F-0001",
            "prevState": "gone",
            "reason": "First pin deleted.",
            "replacedBy": None,
            "unboundClaims": [],
            "prevSurface": "api",
            "prevKind": "fact",
            "prevSummary": "",
            "prevPins": [],
            "prevFlag": None,
            "prevLeafKey": "",
            "prevSectionKey": "sec-limits",
            "prevInternalExecution": False,
            "prevClaims": [],
        }
        rebind = _binding(
            "CLM-001",
            7,
            CLM_001_TEXT,
            ["PROD-API-F-0002"],
            why="Re-cites limit fact instead.",
            prev_state="fresh",
            prev_codes=(),
            existed=True,
        )
        form = write_staged_form(
            tmp_path / "forged.json",
            run_id="run-f",
            retired=[retirement],
            bindings=[rebind],
            exceptions=[exception("claim-unchanged", "CLM-001", "Sentence still holds.")],
        )
        if (
            refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "still-supported", "PROD-API-F-0001")
            is not None
        ):
            assert read_fact_rows(ws, "PROD-API-F-0001") != []
        return

    patches = [add_source_file(ws, LINKS_PATH, LINKS_PY)]
    first_pin = pin_dict(path=LINKS_PATH, symbol=LINKS_SYMBOL, quote=LINKS_QUOTE, text=LINKS_PY)
    if defect == "quote-in-symbol":
        patches.append(add_source_file(ws, EXPORTS_PATH, EXPORTS_PY))
        second_pin = pin_dict(
            path=EXPORTS_PATH,
            symbol=EXPORTS_SYMBOL,
            quote="def export_batch_report(id: str) -> int:",
            text=EXPORTS_PY,
        )
    else:
        second_pin = pin_dict(
            path=VALIDATOR_PATH, symbol="validate_batch", quote="!payload.is_empty()", text=VALIDATOR_RS
        )
    ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", *patches))})
    proposal = {
        "code": "PROD-API-F-0011",
        "surface": "api",
        "summary": "Multi-pin proposal.",
        "flag": None,
        "pins": [first_pin, second_pin],
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", proposed=[proposal])
    if defect == "quote-in-symbol":
        if (
            refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "quote-in-symbol", "PROD-API-F-0011")
            is not None
        ):
            assert read_fact_rows(ws, "PROD-API-F-0011") == []
    else:
        if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "not-new", "PROD-API-F-0011") is not None:
            assert read_fact_rows(ws, "PROD-API-F-0011") == []


@pytest.mark.parametrize("kind", ["proposed", "updating"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_an_empty_quote_in_staged_form(tmp_path: Path, entry: str, kind: str) -> None:
    if kind == "proposed":
        ws = given_new_code(given_workspace(tmp_path))
        form = write_staged_form(
            tmp_path / "forged.json", run_id="run-f", proposed=[_links_proposal("PROD-API-F-0011", quote="")]
        )
        if (
            refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "quote-in-symbol", "PROD-API-F-0011")
            is not None
        ):
            assert read_fact_rows(ws, "PROD-API-F-0011") == []
    else:
        ws = _drift_limit_and_check(given_workspace(tmp_path))
        form = write_staged_form(tmp_path / "forged.json", run_id="run-f", updating=[_limit_update("", [])])
        if (
            refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "quote-in-symbol", "PROD-API-F-0002")
            is not None
        ):
            [row] = read_fact_rows(ws, "PROD-API-F-0002")
            assert row["claim"] == "Caps default batch payload size at 5 MB." and row["state"] == "stale"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_a_binding_with_no_codes_no_prose_and_not_structural(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    line = append_docs(ws, VALIDATION_SENTENCE)
    binding = {
        **_binding("CLM-005", line, VALIDATION_SENTENCE, [], why="Empty target kind.", existed=False),
        "proseRef": None,
        "structural": False,
    }
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "no-fact", "CLM-005") is not None:
        assert docsmap_piece_at(ws, line)["state"] == "unbound"


@pytest.mark.parametrize("line", [0, 6, 99], ids=["zero", "blank-line", "past-end"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_checks_line_on_page_in_staged_form(tmp_path: Path, entry: str, line: int) -> None:
    ws = given_workspace(tmp_path)
    binding = _binding("CLM-005", line, VALIDATION_SENTENCE, ["PROD-API-F-0001"], why="Invalid line target.")
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", bindings=[binding])

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "line-on-page", "CLM-005") is not None:
        assert all("CLM-005" not in p["claimCodes"] for p in docsmap_pieces(ws))
