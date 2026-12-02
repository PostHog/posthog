"""Rules for fact writes and change detection: net-new proposals, check buckets, and retirement."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .conftest import (
    COUNT_ITEMS_QUOTE,
    COUNT_ITEMS_RS,
    EXPORTS_PATH,
    EXPORTS_PIN,
    EXPORTS_PY,
    HAS_ITEMS_RS,
    LINKS_PATH,
    LINKS_PIN,
    LINKS_PY,
    LINKS_QUOTE,
    LINKS_SYMBOL,
    REPEATED_LINE,
    SampleWorkspace,
    add_second_pin,
    add_source_file,
    append_to_source_file,
    assert_refused,
    change_source_file,
    clone_workspace,
    given_new_code,
    given_workspace,
    propose_args,
    read_fact_rows,
    set_fact_port,
    with_env,
    write_patch,
)

VALIDATOR_PATH = "src/ingest/validator.rs"
VALIDATE_PIN = f"app:{VALIDATOR_PATH}#validate_batch"
VALIDATE_QUOTE = 'let event_tag = "$batch_item";'
LEGACY_PATH = "products/sample_product/backend/legacy_sync.py"
LEGACY_BODY_QUOTE = 'return [f"sync-{team_id}"]'
GUARD_PATH = "src/ingest/batch_guard.rs"
GUARD_RS = "pub fn guard_batch(payload: &[u8]) -> bool {\n    payload.len() <= 64\n}\n"


def _propose(ws: SampleWorkspace, *extra: str, pin: str, quote: str, run_id: str = "run-1"):
    return ws.run([*propose_args(pin=pin, quote=quote, summary="Proposed fact."), *extra], role="writer", run_id=run_id)


def _check(ws: SampleWorkspace, patch_path: Path) -> dict:
    return ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")


def _codes(checked: dict, bucket: str) -> list[str]:
    return [f["code"] for f in checked["facts"][bucket]]


# --- Net-new on propose ---


def test_propose_refuses_without_the_change_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    add_source_file(ws, LINKS_PATH, LINKS_PY)
    assert "FACTS_DIFF" not in ws.env

    assert_refused(ws.run(propose_args(), role="writer", run_id="run-1"), "diff-required")


@pytest.mark.parametrize("change", ["file-not-in-diff", "added-line-repeats-a-line-of-the-symbol"])
def test_propose_refuses_code_that_is_not_new_in_the_change(tmp_path: Path, change: str) -> None:
    ws = given_workspace(tmp_path)
    if change == "file-not-in-diff":
        ws = given_new_code(ws)
    else:
        # The diff adds a `}` line that also closes `validate_batch`; only its position says it is outside the symbol.
        validate_lines = (ws.source_dir / VALIDATOR_PATH).read_text().splitlines()
        assert set(COUNT_ITEMS_RS.splitlines()) & set(validate_lines) == {"}"}
        patch = append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS)
        ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", patch))})

    assert_refused(_propose(ws, pin=VALIDATE_PIN, quote="!payload.is_empty()"), "not-new")


def test_propose_refuses_an_untouched_line_inside_a_changed_symbol(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    text = (ws.source_dir / VALIDATOR_PATH).read_text()
    changed = text.replace("    !payload.is_empty()", "    let _size = payload.len();\n    !payload.is_empty()")
    ws = with_env(
        ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, changed)))}
    )

    assert_refused(_propose(ws, pin=VALIDATE_PIN, quote="!payload.is_empty() && !event_tag.is_empty()"), "not-new")


def test_propose_matches_added_lines_by_position_not_by_text(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert REPEATED_LINE in (ws.source_dir / VALIDATOR_PATH).read_text().splitlines()
    patch = append_to_source_file(ws, VALIDATOR_PATH, HAS_ITEMS_RS)
    ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", patch))})
    quote = REPEATED_LINE.strip()

    assert_refused(_propose(ws, pin=VALIDATE_PIN, quote=quote), "not-new")
    proposed = ws.run_json(
        propose_args(pin=f"app:{VALIDATOR_PATH}#has_batch_items", quote=quote), role="writer", run_id="run-1"
    )
    assert proposed["code"] == "PROD-API-F-0011"


def _limit_drift_with(ws: SampleWorkspace, *extra_patches: str) -> SampleWorkspace:
    patch = change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")
    patch_path = write_patch(ws, "change.patch", patch, *extra_patches)
    checked = _check(ws, patch_path)
    assert _codes(checked, "stale") == ["PROD-API-F-0002"]
    return with_env(ws, {"FACTS_DIFF": str(patch_path)})


def test_edit_refuses_moving_a_stale_fact_onto_unchanged_code(tmp_path: Path) -> None:
    ws = _limit_drift_with(given_workspace(tmp_path))

    res = ws.run(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Rejects empty batches.",
            "--pin",
            VALIDATE_PIN,
            "--quote",
            "!payload.is_empty()",
        ],
        role="writer",
        run_id="run-1",
    )
    assert_refused(res, "moves-fact")


def test_edit_refuses_moving_a_stale_fact_off_its_own_symbol_onto_new_code(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    ws = _limit_drift_with(ws, append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS))

    res = ws.run(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Counts batch items against the cap.",
            "--pin",
            f"app:{VALIDATOR_PATH}#count_batch_items",
            "--quote",
            COUNT_ITEMS_QUOTE,
        ],
        role="writer",
        run_id="run-1",
    )
    assert_refused(res, "moves-fact")


def test_edit_repins_a_fact_with_a_gone_pin_to_its_surviving_symbol_and_new_code(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=False)
    patch_path = write_patch(
        ws,
        "change.patch",
        change_source_file(ws, GUARD_PATH, None),
        append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS),
    )
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    assert _codes(_check(ws, patch_path), "stale") == ["PROD-API-F-0001"]

    edited = ws.run_json(
        [
            "edit",
            "PROD-API-F-0001",
            "--pin",
            VALIDATE_PIN,
            "--quote",
            VALIDATE_QUOTE,
            "--pin",
            f"app:{VALIDATOR_PATH}#count_batch_items",
            "--quote",
            COUNT_ITEMS_QUOTE,
        ],
        role="writer",
        run_id="run-1",
    )
    assert edited["state"] == "updating"
    assert [p["symbol"] for p in edited["pins"]] == ["validate_batch", "count_batch_items"]


@pytest.mark.parametrize("surface", ["api", "py"])
def test_propose_refuses_a_duplicate_of_a_live_fact(tmp_path: Path, surface: str) -> None:
    ws = given_workspace(tmp_path)
    text = (ws.source_dir / VALIDATOR_PATH).read_text()
    # Re-indenting the quoted line makes the diff add it, so the copy of PROD-API-F-0001 is the only defect.
    changed = text.replace(f"    {VALIDATE_QUOTE}", f"        {VALIDATE_QUOTE}")
    ws = with_env(
        ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, changed)))}
    )

    argv = ["propose", "--surface", surface, "--summary", "Copies a live fact.", "--pin", VALIDATE_PIN]
    res = ws.run([*argv, "--quote", VALIDATE_QUOTE], role="writer", run_id="run-1")
    assert_refused(res, "duplicate")
    assert "PROD-API-F-0001" in res.stderr


def test_propose_accepts_a_new_symbol_in_a_file_that_already_has_facts(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_path = write_patch(ws, "change.patch", append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS))

    argv = propose_args(pin=f"app:{VALIDATOR_PATH}#count_batch_items", quote=COUNT_ITEMS_QUOTE)
    proposed = ws.run_json([*argv, "--diff", str(patch_path)], role="writer", run_id="run-1")
    assert proposed["code"] == "PROD-API-F-0011" and proposed["state"] == "proposed"


# --- Change detection ---


def test_check_lists_a_new_symbol_in_a_pinned_file_as_unmapped(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_path = write_patch(ws, "change.patch", append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS))

    checked = _check(ws, patch_path)
    assert checked["action"] == "triage"
    assert checked["unmappedSymbols"] == [{"repo": "app", "path": VALIDATOR_PATH, "symbol": "count_batch_items"}]
    for bucket in ("recheck", "stale", "gone"):
        assert "PROD-API-F-0001" not in _codes(checked, bucket)


def test_check_lists_a_new_file_and_its_symbols_as_unmapped(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_path = write_patch(ws, "change.patch", add_source_file(ws, LINKS_PATH, LINKS_PY))

    checked = _check(ws, patch_path)
    assert checked["action"] == "triage"
    assert checked["unmappedFiles"] == [LINKS_PATH]
    assert checked["unmappedSymbols"] == [{"repo": "app", "path": LINKS_PATH, "symbol": LINKS_SYMBOL}]


def _give_validate_batch_a_guard_pin(ws: SampleWorkspace, *, first: bool) -> None:
    (ws.source_dir / GUARD_PATH).write_text(GUARD_RS)
    add_second_pin(
        ws,
        "PROD-API-F-0001",
        path=GUARD_PATH,
        symbol="guard_batch",
        quote="payload.len() <= 64",
        slice_text=GUARD_RS,
        first=first,
    )


@pytest.mark.parametrize("guard_first", [False, True], ids=["guard-pin-last", "guard-pin-first"])
def test_check_marks_a_partly_deleted_fact_stale_so_it_can_be_repinned(tmp_path: Path, guard_first: bool) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=guard_first)
    text = (ws.source_dir / VALIDATOR_PATH).read_text()
    patch_path = write_patch(
        ws,
        "change.patch",
        change_source_file(ws, GUARD_PATH, None),
        change_source_file(ws, VALIDATOR_PATH, text.replace("!payload.is_empty()", "payload.len() >= 1")),
    )

    checked = _check(ws, patch_path)
    assert _codes(checked, "stale") == ["PROD-API-F-0001"]
    assert "PROD-API-F-0001" not in _codes(checked, "gone") + _codes(checked, "recheck")

    edited = ws.run_json(
        ["edit", "PROD-API-F-0001", "--pin", VALIDATE_PIN, "--quote", VALIDATE_QUOTE],
        role="writer",
        run_id="run-1",
    )
    assert edited["state"] == "updating" and [p["path"] for p in edited["pins"]] == [VALIDATOR_PATH]


@pytest.mark.parametrize("guard_first", [False, True], ids=["guard-pin-last", "guard-pin-first"])
def test_check_takes_stale_over_recheck_across_a_facts_pins(tmp_path: Path, guard_first: bool) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=guard_first)
    validator = (ws.source_dir / VALIDATOR_PATH).read_text()
    patch_path = write_patch(
        ws,
        "change.patch",
        # The guard pin loses its quote (stale); the validator pin keeps its quote in a changed body (recheck).
        change_source_file(ws, GUARD_PATH, GUARD_RS.replace("payload.len() <= 64", "payload.len() <= 128")),
        change_source_file(ws, VALIDATOR_PATH, validator.replace("!payload.is_empty()", "payload.len() >= 1")),
    )

    checked = _check(ws, patch_path)
    assert _codes(checked, "stale") == ["PROD-API-F-0001"]
    assert "PROD-API-F-0001" not in _codes(checked, "recheck")


@pytest.mark.parametrize("guard_first", [False, True], ids=["guard-pin-last", "guard-pin-first"])
def test_check_marks_a_fact_with_one_pin_gone_and_one_unchanged_stale(tmp_path: Path, guard_first: bool) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=guard_first)
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, GUARD_PATH, None))

    checked = _check(ws, patch_path)
    assert _codes(checked, "stale") == ["PROD-API-F-0001"]
    assert "PROD-API-F-0001" not in _codes(checked, "gone")


def test_check_marks_a_fact_gone_only_when_every_pin_is_gone(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=False)
    patch_path = write_patch(
        ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, None), change_source_file(ws, GUARD_PATH, None)
    )

    checked = _check(ws, patch_path)
    assert _codes(checked, "gone") == ["PROD-API-F-0001"]


# --- Retire ---


def test_retire_refuses_a_live_symbol_even_with_force_or_replacement(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    proposed = ws.run_json(propose_args(), role="writer", run_id="run-1")

    for extra in ([], ["--force"], ["--replaced-by", proposed["code"]]):
        res = ws.run(
            ["retire", "PROD-API-F-0001", "--reason", "Superseded in docs.", *extra], role="writer", run_id="run-1"
        )
        assert_refused(res, "still-supported")


@pytest.mark.parametrize("replaced", [False, True], ids=["plain", "replaced-by"])
def test_retire_still_works_for_a_gone_fact(tmp_path: Path, replaced: bool) -> None:
    ws = given_workspace(tmp_path)
    change_source_file(ws, "products/sample_product/backend/legacy_sync.py", None)
    ws.run_json("check --repo app --commit c2", role="judge")
    ws = given_new_code(ws)
    extra: list[str] = []
    if replaced:
        extra = ["--replaced-by", ws.run_json(propose_args(), role="writer", run_id="run-1")["code"]]

    out = ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed.", *extra], role="writer", run_id="run-1")
    assert out["state"] == "retired"
    assert out["replacedBy"] == (extra[1] if replaced else None)


def test_retire_refuses_a_gone_fact_whose_symbol_came_back(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    legacy = (ws.source_dir / LEGACY_PATH).read_text()
    change_source_file(ws, LEGACY_PATH, None)
    checked = ws.run_json("check --repo app --commit c2", role="judge")
    assert _codes(checked, "gone") == ["PROD-PY-F-0001"]
    change_source_file(ws, LEGACY_PATH, legacy)

    res = ws.run(["retire", "PROD-PY-F-0001", "--reason", "Marked gone."], role="writer", run_id="run-1")
    assert_refused(res, "still-supported")


def test_retire_accepts_a_stale_fact_whose_quote_left_its_symbol(tmp_path: Path) -> None:
    ws = _limit_drift_with(given_workspace(tmp_path))

    out = ws.run_json(["retire", "PROD-API-F-0002", "--reason", "The 5 MB cap is gone."], role="writer", run_id="run-1")
    assert out["state"] == "retired" and out["prevState"] == "stale"


def test_edit_refuses_repinning_a_fact_with_a_gone_pin_onto_unchanged_code(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=False)
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, GUARD_PATH, None))
    ws = with_env(ws, {"FACTS_DIFF": str(patch_path)})
    assert _codes(_check(ws, patch_path), "stale") == ["PROD-API-F-0001"]

    res = ws.run(
        [
            "edit",
            "PROD-API-F-0001",
            "--pin",
            VALIDATE_PIN,
            "--quote",
            VALIDATE_QUOTE,
            "--pin",
            f"app:{LEGACY_PATH}#list_legacy_syncs",
            "--quote",
            LEGACY_BODY_QUOTE,
        ],
        role="writer",
        run_id="run-1",
    )
    assert_refused(res, "not-new")


def test_edit_refuses_adding_a_new_pin_without_the_change_diff(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=False)
    patch_path = write_patch(
        ws,
        "change.patch",
        change_source_file(ws, GUARD_PATH, None),
        append_to_source_file(ws, VALIDATOR_PATH, COUNT_ITEMS_RS),
    )
    assert _codes(_check(ws, patch_path), "stale") == ["PROD-API-F-0001"]
    assert "FACTS_DIFF" not in ws.env

    res = ws.run(
        [
            "edit",
            "PROD-API-F-0001",
            "--pin",
            VALIDATE_PIN,
            "--quote",
            VALIDATE_QUOTE,
            "--pin",
            f"app:{VALIDATOR_PATH}#count_batch_items",
            "--quote",
            COUNT_ITEMS_QUOTE,
        ],
        role="writer",
        run_id="run-1",
    )
    assert_refused(res, "diff-required")


@pytest.mark.parametrize("case", ["symbol-returned", "moved-to-new-code"])
def test_edit_accepts_a_gone_fact_when_its_symbol_returns_or_moves_to_new_code(tmp_path: Path, case: str) -> None:
    sandbox = given_workspace(tmp_path / "sandbox")
    legacy = (sandbox.source_dir / LEGACY_PATH).read_text()
    if case == "symbol-returned":
        change_source_file(sandbox, LEGACY_PATH, None)
        checked = sandbox.run_json("check --repo app --commit c2", role="judge")
        assert _codes(checked, "gone") == ["PROD-PY-F-0001"]
        absent_res = sandbox.run(
            ["edit", "PROD-PY-F-0001", "--summary", "Still absent."], role="writer", run_id="run-1"
        )
        assert_refused(absent_res, "quote-in-symbol")
        change_source_file(sandbox, LEGACY_PATH, legacy)
        argv = [
            "edit",
            "PROD-PY-F-0001",
            "--pin",
            f"app:{LEGACY_PATH}#list_legacy_syncs",
            "--quote",
            "def list_legacy_syncs(team_id: int) -> list[str]:",
        ]
        expected_symbol = "list_legacy_syncs"
    else:
        patch_path = write_patch(
            sandbox,
            "change.patch",
            change_source_file(sandbox, LEGACY_PATH, None),
            add_source_file(sandbox, LINKS_PATH, LINKS_PY),
        )
        sandbox = with_env(sandbox, {"FACTS_DIFF": str(patch_path)})
        checked = _check(sandbox, patch_path)
        assert _codes(checked, "gone") == ["PROD-PY-F-0001"]
        argv = [
            "edit",
            "PROD-PY-F-0001",
            "--summary",
            "Resolves span IDs to trace links.",
            "--pin",
            LINKS_PIN,
            "--quote",
            LINKS_QUOTE,
        ]
        expected_symbol = LINKS_SYMBOL

    server = clone_workspace(sandbox, tmp_path / "server")
    edited = sandbox.run_json(argv, role="writer", run_id="run-1")
    assert edited["state"] == "updating" and edited["prevState"] == "gone"
    assert [p["symbol"] for p in edited["pins"]] == [expected_symbol]

    form = tmp_path / "run-1.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
    server.run_json(["settle", "run-1", "--pr", "14", "--merged", "--staged", str(form)], role="server")
    [row] = read_fact_rows(server, "PROD-PY-F-0001")
    assert row["symbol"] == expected_symbol and row.get("state", "fresh") == "fresh"


@pytest.mark.parametrize("defect", ["quote-in-symbol", "not-new"])
def test_propose_checks_quote_and_newness_on_every_pin(tmp_path: Path, defect: str) -> None:
    ws = given_workspace(tmp_path)
    patches = [add_source_file(ws, LINKS_PATH, LINKS_PY)]
    if defect == "quote-in-symbol":
        patches.append(add_source_file(ws, EXPORTS_PATH, EXPORTS_PY))
        second_pin = ["--pin", EXPORTS_PIN, "--quote", "def export_batch_report(id: str) -> int:"]
    else:
        second_pin = ["--pin", VALIDATE_PIN, "--quote", "!payload.is_empty()"]
    ws = with_env(ws, {"FACTS_DIFF": str(write_patch(ws, "change.patch", *patches))})

    res = ws.run([*propose_args(), *second_pin], role="writer", run_id="run-1")
    if defect == "quote-in-symbol":
        assert_refused(res, "quote-in-symbol")
    else:
        assert_refused(res, "not-new")


def test_retire_refuses_a_multi_pin_fact_when_only_its_second_pin_is_still_supported(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    _give_validate_batch_a_guard_pin(ws, first=False)
    patch_path = write_patch(ws, "change.patch", change_source_file(ws, VALIDATOR_PATH, None))
    assert _codes(_check(ws, patch_path), "stale") == ["PROD-API-F-0001"]

    res = ws.run(["retire", "PROD-API-F-0001", "--reason", "First pin was deleted."], role="writer", run_id="run-1")
    assert_refused(res, "still-supported")


@pytest.mark.parametrize("command", ["propose", "edit"])
@pytest.mark.parametrize("empty_quote", ["", "   "], ids=["empty", "spaces"])
def test_propose_and_edit_refuse_an_empty_quote(tmp_path: Path, command: str, empty_quote: str) -> None:
    if command == "propose":
        ws = given_new_code(given_workspace(tmp_path))
        argv = propose_args(quote=empty_quote)
    else:
        ws = _limit_drift_with(given_workspace(tmp_path))
        argv = [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            empty_quote,
        ]

    res = ws.run(argv, role="writer", run_id="run-1")
    assert_refused(res, "quote-in-symbol")


# --- Ports on propose and edit ---


def test_propose_with_port_persists_through_export_and_settle(tmp_path: Path) -> None:
    sandbox = given_new_code(given_workspace(tmp_path / "sandbox"))
    set_fact_port(sandbox, "PROD-API-F-0003", kind="event", direction="handle", key="$sample_event")
    server = clone_workspace(sandbox, tmp_path / "server")

    proposed = sandbox.run_json(
        [*propose_args(), "--port", "event:emit:$sample_event", "--port", "store:write:cfg:batch"],
        role="writer",
        run_id="run-1",
    )
    form = tmp_path / "run-1.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
    server.run_json(["settle", "run-1", "--pr", "12", "--merged", "--staged", str(form)], role="server")
    impacted = server.run_json("impact PROD-API-F-0011")

    expected_ports = [
        {"kind": "event", "direction": "emit", "key": "$sample_event"},
        {"kind": "store", "direction": "write", "key": "cfg:batch"},
    ]
    assert proposed["code"] == "PROD-API-F-0011" and proposed["ports"] == expected_ports
    assert json.loads(form.read_text(encoding="utf-8"))["staged"]["proposed"][0]["ports"] == expected_ports
    assert {(r["port_kind"], r["port_dir"], r["port_key"]) for r in read_fact_rows(server, "PROD-API-F-0011")} == {
        ("event", "emit", "$sample_event"),
        ("store", "write", "cfg:batch"),
    }
    hits = {(c["claimId"], c["direction"]): c["via"] for p in impacted["pages"] for c in p["claims"]}
    assert hits[("CLM-004", "downstream")] == ["PROD-API-F-0011", "event:$sample_event", "PROD-API-F-0003"]


def test_edit_with_port_updates_fact_ports_on_settle(tmp_path: Path) -> None:
    sandbox = _limit_drift_with(given_workspace(tmp_path / "sandbox"))
    set_fact_port(sandbox, "PROD-API-F-0002", kind="store", direction="write", key="cfg:legacy")
    server = clone_workspace(sandbox, tmp_path / "server")

    edited = sandbox.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
            "--port",
            "store:read:cfg:batch",
        ],
        role="writer",
        run_id="run-1",
    )
    form = tmp_path / "run-1.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
    server.run_json(["settle", "run-1", "--pr", "13", "--merged", "--staged", str(form)], role="server")

    expected_ports = [{"kind": "store", "direction": "read", "key": "cfg:batch"}]
    staged_edit = json.loads(form.read_text(encoding="utf-8"))["staged"]["updating"][0]
    assert edited["state"] == "updating" and edited["ports"] == expected_ports
    assert staged_edit["ports"] == expected_ports
    assert staged_edit["prevPorts"] == [{"kind": "store", "direction": "write", "key": "cfg:legacy"}]
    assert [(r["port_kind"], r["port_dir"], r["port_key"]) for r in read_fact_rows(server, "PROD-API-F-0002")] == [
        ("store", "read", "cfg:batch")
    ]


def test_edit_without_port_preserves_existing_ports_on_settle(tmp_path: Path) -> None:
    sandbox = _limit_drift_with(given_workspace(tmp_path / "sandbox"))
    set_fact_port(sandbox, "PROD-API-F-0002", kind="store", direction="write", key="cfg:legacy")
    server = clone_workspace(sandbox, tmp_path / "server")

    edited = sandbox.run_json(
        [
            "edit",
            "PROD-API-F-0002",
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
    form = tmp_path / "run-1.json"
    sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
    server.run_json(["settle", "run-1", "--pr", "13", "--merged", "--staged", str(form)], role="server")

    preserved = [{"kind": "store", "direction": "write", "key": "cfg:legacy"}]
    assert edited["state"] == "updating" and edited["ports"] == preserved
    assert json.loads(form.read_text(encoding="utf-8"))["staged"]["updating"][0]["ports"] == preserved
    assert [(r["port_kind"], r["port_dir"], r["port_key"]) for r in read_fact_rows(server, "PROD-API-F-0002")] == [
        ("store", "write", "cfg:legacy")
    ]


@pytest.mark.parametrize("command", ["propose", "edit"])
def test_propose_and_edit_stdin_persist_valid_ports_on_settle(tmp_path: Path, command: str) -> None:
    if command == "propose":
        sandbox = given_new_code(given_workspace(tmp_path / "sandbox"))
        server = clone_workspace(sandbox, tmp_path / "server")
        port_obj = {"kind": "event", "direction": "emit", "key": "$sample_event"}
        payload = json.dumps(
            {
                "facts": [
                    {
                        "surface": "api",
                        "summary": "Resolves span IDs to trace links.",
                        "pins": [{"repo": "app", "path": LINKS_PATH, "symbol": LINKS_SYMBOL, "quote": LINKS_QUOTE}],
                        "ports": [port_obj],
                    }
                ]
            }
        )
        out = sandbox.run_json(["propose", "--run", "run-1", "--stdin"], role="writer", stdin_text=payload)
        form = tmp_path / "run-1.json"
        sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
        server.run_json(["settle", "run-1", "--pr", "15", "--merged", "--staged", str(form)], role="server")
        assert out["facts"][0]["ports"] == [port_obj]
        assert [(r["port_kind"], r["port_dir"], r["port_key"]) for r in read_fact_rows(server, "PROD-API-F-0011")] == [
            ("event", "emit", "$sample_event")
        ]
    else:
        sandbox = _limit_drift_with(given_workspace(tmp_path / "sandbox"))
        server = clone_workspace(sandbox, tmp_path / "server")
        port_obj = {"kind": "store", "direction": "read", "key": "cfg:batch"}
        payload = json.dumps(
            {
                "edits": [
                    {
                        "code": "PROD-API-F-0002",
                        "summary": "Caps default batch payload size at 12 MB.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "src/ingest/limits.rs",
                                "symbol": "MAX_BATCH_BYTES",
                                "quote": "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
                            }
                        ],
                        "ports": [port_obj],
                    }
                ]
            }
        )
        out = sandbox.run_json(["edit", "--run", "run-1", "--stdin"], role="writer", stdin_text=payload)
        form = tmp_path / "run-1.json"
        sandbox.run_json(["export", "--out", str(form)], role="writer", run_id="run-1")
        server.run_json(["settle", "run-1", "--pr", "16", "--merged", "--staged", str(form)], role="server")
        assert out["edits"][0]["ports"] == [port_obj]
        assert [(r["port_kind"], r["port_dir"], r["port_key"]) for r in read_fact_rows(server, "PROD-API-F-0002")] == [
            ("store", "read", "cfg:batch")
        ]


@pytest.mark.parametrize("command", ["propose", "edit"])
@pytest.mark.parametrize(
    "bad_port",
    ["badport", "event:emit:", "event:emit:   ", ":emit:key", "   :emit:key", "event:unknown:key"],
    ids=["missing-colons", "empty-key", "whitespace-key", "empty-kind", "whitespace-kind", "invalid-direction"],
)
def test_propose_and_edit_refuse_malformed_port(tmp_path: Path, command: str, bad_port: str) -> None:
    if command == "propose":
        ws = given_new_code(given_workspace(tmp_path))
        argv = [*propose_args(), "--port", bad_port]
    else:
        ws = _limit_drift_with(given_workspace(tmp_path))
        argv = [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps default batch payload size at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
            "--port",
            bad_port,
        ]

    res = ws.run(argv, role="writer", run_id="run-1")
    assert_refused(res, "port-format")


@pytest.mark.parametrize("command", ["propose", "edit"])
@pytest.mark.parametrize(
    "bad_port",
    [
        {"kind": "event", "direction": "unknown", "key": "k"},
        {"kind": "", "direction": "emit", "key": "k"},
        {"kind": "   ", "direction": "emit", "key": "k"},
        {"kind": "event", "direction": "emit", "key": ""},
        {"kind": "event", "direction": "emit", "key": "   "},
    ],
    ids=["invalid-direction", "empty-kind", "whitespace-kind", "empty-key", "whitespace-key"],
)
def test_propose_and_edit_stdin_refuse_malformed_ports(tmp_path: Path, command: str, bad_port: dict[str, str]) -> None:
    if command == "propose":
        ws = given_new_code(given_workspace(tmp_path))
        payload = json.dumps(
            {
                "facts": [
                    {
                        "surface": "api",
                        "summary": "Resolves span IDs to trace links.",
                        "pins": [{"repo": "app", "path": LINKS_PATH, "symbol": LINKS_SYMBOL, "quote": LINKS_QUOTE}],
                        "ports": [bad_port],
                    }
                ]
            }
        )
        res = ws.run(["propose", "--run", "run-1", "--stdin"], role="writer", stdin_text=payload)
    else:
        ws = _limit_drift_with(given_workspace(tmp_path))
        payload = json.dumps(
            {
                "edits": [
                    {
                        "code": "PROD-API-F-0002",
                        "summary": "Caps default batch payload size at 12 MB.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "src/ingest/limits.rs",
                                "symbol": "MAX_BATCH_BYTES",
                                "quote": "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
                            }
                        ],
                        "ports": [bad_port],
                    }
                ]
            }
        )
        res = ws.run(["edit", "--run", "run-1", "--stdin"], role="writer", stdin_text=payload)

    assert_refused(res, "port-format")
