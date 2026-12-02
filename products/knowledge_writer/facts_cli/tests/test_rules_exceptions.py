"""Rules for contesting policy rules: an explicit, reasoned exception per rule and target, checked by the server."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from .conftest import (
    LINKS_PATH,
    LINKS_PY,
    LINKS_SYMBOL,
    OVERVIEW_PAGE,
    RULES,
    RuleLevel,
    SampleWorkspace,
    append_docs,
    assert_refused,
    change_source_file,
    clean_server_from,
    clone_workspace,
    contest,
    docsmap_piece_at,
    docsmap_piece_for_claim,
    docsmap_piece_with_text,
    exception,
    given_new_code,
    given_workspace,
    pin_dict,
    read_codes_file,
    read_fact_rows,
    refusal_token,
    refused_at_verify_skipped_at_settle,
    register_snapshot,
    replace_docs_text,
    skip_entry,
    sync_merged_changes,
    with_env,
    write_patch,
    write_staged_form,
)

ENTRIES = ["verify", "settle"]
VALIDATOR_PATH = "src/ingest/validator.rs"
VALIDATE_TARGET = f"app:{VALIDATOR_PATH}#validate_batch"
VALIDATE_QUOTE = 'let event_tag = "$batch_item";'
VALIDATOR_RS = (
    "pub fn validate_batch(payload: &[u8]) -> bool {\n"
    '    let event_tag = "$batch_item";\n'
    "    !payload.is_empty() && !event_tag.is_empty()\n"
    "}\n"
)
LINKS_TARGET = f"app:{LINKS_PATH}#{LINKS_SYMBOL}"
LIMITS_PATH = "src/ingest/limits.rs"
OLD_LIMITS = "pub const MAX_BATCH_BYTES: usize = 5_000_000;\n"
NEW_LIMITS = "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n"
LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
CLM_001_TEXT = "The service validates `$batch_item` properties before ingestion."
LEGACY_PATH = "products/sample_product/backend/legacy_sync.py"
LEGACY_SENTENCE = "Configure legacy syncs from the Syncs endpoint."
SNIPPET_PAGE = "contents/docs/_snippets/batch.mdx"
EDIT_LIMIT_ARGS = [
    "edit",
    "PROD-API-F-0002",
    "--summary",
    "Caps default batch payload size at 12 MB.",
    "--pin",
    f"app:{LIMITS_PATH}#MAX_BATCH_BYTES",
    "--quote",
    NEW_LIMITS.strip(),
]


def _export(ws: SampleWorkspace, run_id: str = "run-1"):
    return ws.run(["export", "--out", str(ws.root / f"{run_id}.json")], role="writer", run_id=run_id)


def _export_json(ws: SampleWorkspace, run_id: str = "run-1") -> dict:
    out = ws.root / f"{run_id}.json"
    ws.run_json(["export", "--out", str(out)], role="writer", run_id=run_id)
    return json.loads(out.read_text())


def _settle_merged(ws: SampleWorkspace, form: Path, run_id: str = "run-1") -> dict:
    return ws.run_json(["settle", run_id, "--pr", "9", "--merged", "--staged", str(form)], role="server")


def _bind_json(ws: SampleWorkspace, *args: str, run_id: str = "run-1") -> dict:
    return ws.run_json(["bind", OVERVIEW_PAGE, *args], role="writer", run_id=run_id)


def _server_check(ws: SampleWorkspace, entry: str, form: Path):
    if entry == "verify":
        return ws.run(["verify", "run-f", "--staged", str(form)], role="server")
    return ws.run(["settle", "run-f", "--pr", "9", "--merged", "--staged", str(form)], role="server")


def _accepted(ws: SampleWorkspace, entry: str, form: Path, exceptions: list[dict[str, str]]) -> dict | None:
    if entry == "verify":
        out = ws.run_json(["verify", "run-f", "--staged", str(form)], role="server")
        assert out == {"runId": "run-f", "ok": True, "exceptions": exceptions}
        return None
    settled = _settle_merged(ws, form, run_id="run-f")
    assert settled["exceptions"] == exceptions
    return settled


def _drift_limit_and_check(ws: SampleWorkspace, *extra_patches: str, diff_in_env: bool = True) -> SampleWorkspace:
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, LIMITS_PATH, NEW_LIMITS), *extra_patches)
    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0002"]
    return with_env(ws, {"FACTS_DIFF": str(patch_path)}) if diff_in_env else ws


def _binding(
    claim_id: str,
    line: int,
    text: str,
    codes: list[str],
    *,
    why: str,
    prev_state: str = "unbound",
    prev_codes: tuple[str, ...] = (),
    existed: bool | None = None,
    **extra: object,
) -> dict[str, object]:
    return {
        "claimId": claim_id,
        "page": OVERVIEW_PAGE,
        "line": line,
        "prevState": prev_state,
        "prevCodes": list(prev_codes),
        "codes": codes,
        "proseRef": None,
        "text": text,
        "existedBeforeRun": bool(prev_codes) if existed is None else existed,
        "why": why,
        **extra,
    }


def _proposal(path: str, symbol: str, quote: str, text: str) -> dict[str, object]:
    return {
        "code": "PROD-API-F-0011",
        "surface": "api",
        "summary": f"Proposed fact on {symbol}.",
        "flag": None,
        "pins": [pin_dict(path=path, symbol=symbol, quote=quote, text=text)],
    }


def _limit_update(**override: object) -> dict[str, object]:
    return {
        "code": "PROD-API-F-0002",
        "prevState": "fresh",
        "prevSummary": "",
        "prevPins": [],
        "summary": "Caps default batch payload size at 12 MB.",
        "pins": [pin_dict(path=LIMITS_PATH, symbol="MAX_BATCH_BYTES", quote=NEW_LIMITS.strip(), text=NEW_LIMITS)],
        "affectedClaims": [],
        **override,
    }


def _retirement(code: str, prev_state: str, claim_id: str, pin: dict[str, object]) -> dict[str, object]:
    return {
        "code": code,
        "prevState": "fresh",
        "reason": "Retired by the writer.",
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


def _add_snippet(ws: SampleWorkspace) -> None:
    (ws.docs_dir / SNIPPET_PAGE).parent.mkdir(parents=True, exist_ok=True)
    (ws.docs_dir / SNIPPET_PAGE).write_text("Batches are capped by size.\n")


def _contradicted_limit_rebinding() -> dict[str, object]:
    return _binding(
        "CLM-002",
        9,
        LIMIT_SENTENCE_5MB,
        ["PROD-API-F-0002"],
        why="The sentence states the default.",
        prev_state="fresh",
        prev_codes=(),
        existed=True,
    )


def _reindented_validator(ws: SampleWorkspace) -> tuple[SampleWorkspace, str]:
    changed = VALIDATOR_RS.replace(f"    {VALIDATE_QUOTE}", f"        {VALIDATE_QUOTE}")
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, changed))
    return with_env(ws, {"FACTS_DIFF": str(patch_path)}), changed


# --- Contesting: what it stages and what it refuses ---

MUST_RULES = sorted(rule_id for rule_id, rule in RULES.items() if rule.level == RuleLevel.MUST)


def test_contest_stages_an_exception_and_returns_it(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    why = "The 5 MB default still applies to free plans."

    out = contest(ws, "claim-unchanged", "CLM-002", why)
    assert out == {"runId": "run-1", "rule": "claim-unchanged", "target": "CLM-002", "why": why, "withdrawn": False}


@pytest.mark.parametrize("rule", MUST_RULES)
def test_contest_refuses_a_rule_that_cannot_be_waived(tmp_path: Path, rule: str) -> None:
    ws = given_workspace(tmp_path)
    contest(ws, "claim-unchanged", "CLM-002", "A SHOULD rule is accepted.")

    res = ws.run(["contest", rule, "--target", "PROD-API-F-0001", "--why", "Try it."], role="writer", run_id="run-1")
    assert_refused(res, "cannot-waive")


def test_contest_refuses_a_blank_reason(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)

    res = ws.run(["contest", "claim-unchanged", "--target", "CLM-002", "--why", "  "], role="writer", run_id="run-1")
    assert_refused(res, "reason-required")


def test_export_refuses_an_unused_exception_until_it_is_withdrawn(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _add_snippet(ws)
    needed = contest(ws, "outside-roots", SNIPPET_PAGE, "The snippet is shared by this product's pages.")
    _bind_snippet(ws)
    contest(ws, "claim-unchanged", "CLM-004", "Nothing asked to keep this claim.")

    res = _export(ws)
    assert_refused(res, "unused-exception")
    assert "CLM-004" in res.stderr

    dropped = ws.run_json(
        ["contest", "claim-unchanged", "--target", "CLM-004", "--withdraw"], role="writer", run_id="run-1"
    )
    assert dropped["rule"] == "claim-unchanged" and dropped["target"] == "CLM-004" and dropped["withdrawn"] is True

    form = _export_json(ws)
    assert form["staged"]["exceptions"] == [exception(needed["rule"], needed["target"], needed["why"])]


# --- The server's handling of exceptions in the form ---


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_exception_that_matches_no_violation(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        exceptions=[exception("claim-unchanged", "CLM-004", "Declared in blanket.")],
    )

    refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "unused-exception", "CLM-004")


@pytest.mark.parametrize("rule", [*MUST_RULES, "no-such-rule"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_an_exception_to_a_rule_that_cannot_be_waived(tmp_path: Path, entry: str, rule: str) -> None:
    ws = given_workspace(tmp_path)
    form = write_staged_form(
        tmp_path / "form.json", run_id="run-f", exceptions=[exception(rule, "PROD-API-F-0001", "Waive it.")]
    )

    if refused_at_verify_skipped_at_settle(ws, entry, "run-f", form, "cannot-waive", "PROD-API-F-0001") is not None:
        assert read_codes_file(ws).get("exceptions", []) == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_does_not_accept_a_forged_pin_under_a_quote_exception(tmp_path: Path, entry: str) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    proposal = _proposal(LINKS_PATH, LINKS_SYMBOL, "def resolve_trace_link(span: int) -> int:", LINKS_PY)
    form = write_staged_form(
        tmp_path / "forged.json",
        run_id="run-f",
        proposed=[proposal],
        exceptions=[exception("quote-in-symbol", LINKS_TARGET, "Trust the quote.")],
    )

    # Every broken rule is named, so both the waiver and the forged quote are refused.
    settled = refused_at_verify_skipped_at_settle(
        ws,
        entry,
        "run-f",
        form,
        "cannot-waive",
        LINKS_TARGET,
        also_skipped=[skip_entry("quote-in-symbol", "PROD-API-F-0011")],
    )
    if settled is None:
        assert refusal_token("quote-in-symbol") in _server_check(ws, entry, form).stderr
    else:
        assert read_fact_rows(ws, "PROD-API-F-0011") == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_names_every_rule_a_form_breaks(tmp_path: Path, entry: str) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    line = append_docs(ws, "Most teams never reach the batch cap.")
    proposal = _proposal(LINKS_PATH, LINKS_SYMBOL, "def resolve_trace_link(span: int) -> int:", LINKS_PY)
    binding = _binding("CLM-005", line, "Most teams never reach the batch cap.", ["PROD-API-F-0001"], why="  ")
    form = write_staged_form(tmp_path / "forged.json", run_id="run-f", proposed=[proposal], bindings=[binding])

    settled = refused_at_verify_skipped_at_settle(
        ws,
        entry,
        "run-f",
        form,
        "quote-in-symbol",
        "PROD-API-F-0011",
        also_skipped=[skip_entry("reason-required", "CLM-005")],
    )
    if settled is None:
        assert refusal_token("reason-required") in _server_check(ws, entry, form).stderr


def _two_exception_form(ws: SampleWorkspace, tmp_path: Path) -> tuple[Path, list[dict[str, str]]]:
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    exceptions = [
        exception("claim-unchanged", "CLM-002", "The 5 MB default still applies to free plans."),
        exception("structural-over-facts", "CLM-001", "The sentence only introduces the section."),
    ]
    structural = _binding(
        "CLM-001",
        7,
        CLM_001_TEXT,
        [],
        why="Introduces the section.",
        prev_state="structural",
        prev_codes=(),
        existed=True,
        structural=True,
    )
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        updating=[_limit_update()],
        bindings=[_contradicted_limit_rebinding(), structural],
        contradicted_claims=[],
        exceptions=exceptions,
    )
    return form, exceptions


def test_settle_records_two_exceptions_in_order(tmp_path: Path) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    form, exceptions = _two_exception_form(ws, tmp_path)
    before = datetime.now(timezone.utc).date().isoformat()  # noqa: UP017

    settled = _settle_merged(ws, form, run_id="run-f")
    after = datetime.now(timezone.utc).date().isoformat()  # noqa: UP017
    assert settled["exceptions"] == exceptions
    recorded = read_codes_file(ws)["exceptions"]
    assert [{k: r[k] for k in ("runId", "pr", "rule", "target", "why")} for r in recorded] == [
        {"runId": "run-f", "pr": 9, **e} for e in exceptions
    ]
    assert all(r["date"] in {before, after} for r in recorded)


def test_settle_closed_records_no_exceptions(tmp_path: Path) -> None:
    sandbox = _drift_limit_and_check(given_workspace(tmp_path / "sandbox"))
    form, _ = _two_exception_form(sandbox, tmp_path)
    server = clone_workspace(sandbox, tmp_path / "server")
    before = register_snapshot(server)

    closed = server.run_json(["settle", "run-f", "--pr", "9", "--closed", "--staged", str(form)], role="server")
    assert closed["facts"] == [] and closed["claims"] == [] and closed["codeReferencedHash"] is None
    assert register_snapshot(server) == before
    assert read_codes_file(server).get("exceptions", []) == []
    assert read_codes_file(server)["settledRuns"]["run-f"]["outcome"] == "closed"


# --- claim-unchanged ---


def test_writer_may_contest_rule_claim_unchanged_exports_and_merge_freshens_the_claim(tmp_path: Path) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path / "sandbox"), diff_in_env=False)
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    _bind_json(ws, "--claim", "CLM-002", "--codes", "PROD-API-F-0002", "--why", "The sentence states the default.")
    contest(ws, "claim-unchanged", "CLM-002", "The 5 MB default still applies to free plans.")

    _export_json(ws)
    settled = _settle_merged(sync_merged_changes(ws, server), ws.root / "run-1.json")
    assert {"claimId": "CLM-002", "from": "contradicted", "to": "fresh"} in settled["claims"]
    piece = docsmap_piece_for_claim(server, "CLM-002")
    assert piece["state"] == "fresh" and piece["exception"] == "claim-unchanged"
    assert [e["rule"] for e in read_codes_file(server)["exceptions"]] == ["claim-unchanged"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_contested_claim_unchanged(tmp_path: Path, entry: str) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path))
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")
    rebinding = _contradicted_limit_rebinding()
    exceptions = [exception("claim-unchanged", "CLM-002", "The 5 MB default still applies to free plans.")]
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        updating=[_limit_update()],
        bindings=[rebinding],
        contradicted_claims=[],
        exceptions=exceptions,
    )

    settled = _accepted(ws, entry, form, exceptions)
    if settled is not None:
        piece = docsmap_piece_for_claim(ws, "CLM-002")
        assert piece["state"] == "fresh" and piece["exception"] == "claim-unchanged"


# --- A stranded claim kept through no-fact ---


def _retire_legacy(ws: SampleWorkspace) -> None:
    change_source_file(ws, LEGACY_PATH, None)
    ws.run_json("check --repo app --commit c2", role="judge")


LEGACY_NO_FACT_WHY = "Legacy syncs stay configurable until the migration ends, and no code fact backs that yet."


def test_a_stranded_claim_kept_through_no_fact_exports_and_merges_unverified(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    _retire_legacy(ws)
    server = clone_workspace(ws, tmp_path / "server")
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync module."], role="writer", run_id="run-1")
    _bind_json(ws, "--claim", "CLM-003", "--prose", "spec#legacy-migration", "--why", LEGACY_NO_FACT_WHY)
    contest(ws, "no-fact", "CLM-003", LEGACY_NO_FACT_WHY)

    _export_json(ws)
    server = sync_merged_changes(ws, server)
    replace_docs_text(server, LEGACY_SENTENCE, "Reviewer note added before merge.\n\n" + LEGACY_SENTENCE)
    settled = _settle_merged(server, ws.root / "run-1.json")
    assert settled["exceptions"] == [exception("no-fact", "CLM-003", LEGACY_NO_FACT_WHY)]
    piece = docsmap_piece_with_text(server, LEGACY_SENTENCE)
    assert piece["lines"] == [13, 13] and piece["facts"] == []
    assert piece["state"] == "unverified" and piece["why"] == LEGACY_NO_FACT_WHY and piece["exception"] == "no-fact"
    assert [(e["rule"], e["target"]) for e in read_codes_file(server)["exceptions"]] == [("no-fact", "CLM-003")]


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_a_stranded_claim_kept_through_no_fact(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    legacy = (ws.source_dir / LEGACY_PATH).read_text()
    _retire_legacy(ws)
    pin = pin_dict(
        path=LEGACY_PATH,
        symbol="list_legacy_syncs",
        quote="def list_legacy_syncs(team_id: int) -> list[str]:",
        text=legacy,
    )
    binding = _binding(
        "CLM-003",
        11,
        LEGACY_SENTENCE,
        [],
        why=LEGACY_NO_FACT_WHY,
        prev_state="unbound",
        prev_codes=(),
        existed=True,
        proseRef="spec#legacy-migration",
    )
    exceptions = [exception("no-fact", "CLM-003", LEGACY_NO_FACT_WHY)]
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        retired=[_retirement("PROD-PY-F-0001", "gone", "CLM-003", pin)],
        bindings=[binding],
        exceptions=exceptions,
    )

    settled = _accepted(ws, entry, form, exceptions)
    if settled is not None:
        piece = docsmap_piece_at(ws, 11)
        assert piece["state"] == "unverified" and piece["why"] == LEGACY_NO_FACT_WHY and piece["exception"] == "no-fact"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_refuses_a_standalone_no_fact_exception_with_no_binding(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    legacy = (ws.source_dir / LEGACY_PATH).read_text()
    _retire_legacy(ws)
    pin = pin_dict(
        path=LEGACY_PATH,
        symbol="list_legacy_syncs",
        quote="def list_legacy_syncs(team_id: int) -> list[str]:",
        text=legacy,
    )
    form = write_staged_form(
        tmp_path / "form.json",
        run_id="run-f",
        retired=[_retirement("PROD-PY-F-0001", "gone", "CLM-003", pin)],
        exceptions=[exception("no-fact", "CLM-003", LEGACY_NO_FACT_WHY)],
    )

    settled = refused_at_verify_skipped_at_settle(
        ws,
        entry,
        "run-f",
        form,
        "claim-stranded",
        "CLM-003",
        also_skipped=[skip_entry("unused-exception", "CLM-003")],
    )
    if settled is None:
        assert refusal_token("unused-exception") in _server_check(ws, entry, form).stderr
    else:
        assert all(leaf["code"] != "PROD-PY-F-0001" for leaf in read_codes_file(ws)["retiredLeaves"])
        assert docsmap_piece_for_claim(ws, "CLM-003")["facts"] == ["PROD-PY-F-0001"]


# --- structural-over-facts ---


def test_writer_may_contest_rule_structural_over_facts_lets_bind_through(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    contest(ws, "structural-over-facts", "CLM-001", "The sentence only introduces the section.")

    declared = _bind_json(ws, "--claim", "CLM-001", "--structural", "--why", "Introduces the section.")
    assert declared["state"] == "structural"

    _export_json(ws)
    server = clean_server_from(ws, tmp_path / "server")
    _settle_merged(server, ws.root / "run-1.json")
    piece = docsmap_piece_for_claim(server, "CLM-001")
    assert piece["state"] == "structural" and piece["exception"] == "structural-over-facts"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_contested_structural_over_facts(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    binding = _binding(
        "CLM-001",
        7,
        CLM_001_TEXT,
        [],
        why="Introduces the section.",
        prev_state="structural",
        prev_codes=(),
        existed=True,
        structural=True,
    )
    exceptions = [exception("structural-over-facts", "CLM-001", "The sentence only introduces the section.")]
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding], exceptions=exceptions)

    settled = _accepted(ws, entry, form, exceptions)
    if settled is not None:
        piece = docsmap_piece_for_claim(ws, "CLM-001")
        assert piece["state"] == "structural" and piece["exception"] == "structural-over-facts"


# --- no-fact ---


def test_writer_may_contest_rule_no_fact_exports_and_merge_saves_the_piece_unverified(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path / "sandbox")
    line = append_docs(ws, "Most teams never reach the batch cap.")
    why = "Usage guidance from the product spec, not code behaviour."
    bound = _bind_json(ws, "--line", str(line), "--prose", "spec#usage", "--why", why)
    contest(ws, "no-fact", bound["claimId"], why)

    _export_json(ws)
    server = clean_server_from(ws, tmp_path / "server")
    _settle_merged(server, ws.root / "run-1.json")
    piece = docsmap_piece_at(server, line)
    assert piece["state"] == "unverified" and piece["why"] == why and piece["exception"] == "no-fact"


@pytest.mark.parametrize("entry", ENTRIES)
def test_server_accepts_contested_no_fact(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    sentence = "Most teams never reach the batch cap."
    line = append_docs(ws, sentence)
    why = "Usage guidance from the product spec, not code behaviour."
    binding = _binding("CLM-005", line, sentence, [], why=why, proseRef="spec#usage")
    exceptions = [exception("no-fact", "CLM-005", why)]
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[binding], exceptions=exceptions)

    settled = _accepted(ws, entry, form, exceptions)
    if settled is not None:
        piece = docsmap_piece_at(ws, line)
        assert piece["state"] == "unverified" and piece["exception"] == "no-fact"


# --- outside-roots ---


def _bind_snippet(ws: SampleWorkspace) -> None:
    ws.run_json(
        ["bind", SNIPPET_PAGE, "--line", "1", "--codes", "PROD-API-F-0002", "--why", "States the size cap."],
        role="writer",
        run_id="run-1",
    )


def test_writer_may_contest_rule_outside_roots_lets_export_through(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _add_snippet(ws)
    contest(ws, "outside-roots", SNIPPET_PAGE, "The snippet is shared by this product's pages.")
    _bind_snippet(ws)

    form = _export_json(ws)
    assert [(e["rule"], e["target"]) for e in form["staged"]["exceptions"]] == [("outside-roots", SNIPPET_PAGE)]


SNIPPET_BINDING = {
    "claimId": "CLM-005",
    "page": SNIPPET_PAGE,
    "line": 1,
    "prevState": "unbound",
    "prevCodes": [],
    "codes": ["PROD-API-F-0002"],
    "proseRef": None,
    "text": "Batches are capped by size.",
    "existedBeforeRun": False,
    "why": "States the size cap.",
}


def test_verify_accepts_contested_outside_roots(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _add_snippet(ws)
    exceptions = [exception("outside-roots", SNIPPET_PAGE, "The snippet is shared by this product's pages.")]
    form = write_staged_form(tmp_path / "form.json", run_id="run-f", bindings=[SNIPPET_BINDING], exceptions=exceptions)

    _accepted(ws, "verify", form, exceptions)


@pytest.mark.parametrize("entry", ["export", "verify"])
def test_an_outside_roots_exception_does_not_attribute_the_text(tmp_path: Path, entry: str) -> None:
    ws = given_workspace(tmp_path)
    _add_snippet(ws)
    why = "The snippet is shared by this product's pages."
    if entry == "export":
        contest(ws, "outside-roots", SNIPPET_PAGE, why)
        res = _export(ws)
    else:
        form = write_staged_form(
            tmp_path / "form.json", run_id="run-f", exceptions=[exception("outside-roots", SNIPPET_PAGE, why)]
        )
        res = ws.run(["verify", "run-f", "--staged", str(form)], role="server")

    assert_refused(res, "unattributed-text")
    assert f"{SNIPPET_PAGE}:1" in res.stderr


def test_rewritten_sentences_need_no_exception(tmp_path: Path) -> None:
    ws = _drift_limit_and_check(given_workspace(tmp_path), diff_in_env=False)
    ws.run_json(EDIT_LIMIT_ARGS, role="writer", run_id="run-1")
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, "Batch requests support payloads up to 12 MB by default.")
    _bind_json(ws, "--claim", "CLM-002", "--codes", "PROD-API-F-0002", "--why", "States the new cap.")

    assert _export_json(ws)["staged"]["exceptions"] == []
