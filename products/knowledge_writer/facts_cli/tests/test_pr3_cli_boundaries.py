from __future__ import annotations

import os
import json
import base64
import zipfile
import subprocess
from pathlib import Path

import pytest

import yaml

from products.knowledge_writer.facts_cli import build_facts_cli, limits
from products.knowledge_writer.facts_cli.codes import load_register, validate_register_completeness
from products.knowledge_writer.facts_cli.schema import STAGED_CHANGE_FORMAT_VERSION
from products.knowledge_writer.facts_cli.staged import (
    StagedFactsChange,
    StagedFilePatch,
    dump_staged_change,
    load_staged_change,
)

from .conftest import (
    EXPORTS_PATH,
    EXPORTS_PIN,
    EXPORTS_PY,
    EXPORTS_QUOTE,
    LINKS_PIN,
    LINKS_QUOTE,
    OVERVIEW_PAGE,
    SampleWorkspace,
    add_source_file,
    append_docs,
    clean_server_from,
    docsmap_piece_at,
    docsmap_piece_for_claim,
    given_new_code,
    given_workspace,
    pin_dict,
    propose_args,
    read_docsmap,
    read_fact_rows,
    replace_docs_text,
    with_env,
    write_staged_form,
)


def test_bind_and_propose_reject_path_traversal_and_symlinks(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    outside_doc = tmp_path / "outside.mdx"
    outside_doc.write_text("Outside docs text.\n", encoding="utf-8")
    link_doc = ws.docs_dir / "contents/docs/sample-product/link.mdx"
    link_doc.symlink_to(outside_doc)

    for bad_page in ("../outside.mdx", "contents/docs/sample-product/link.mdx"):
        res = ws.run(
            ["bind", bad_page, "--line", "1", "--codes", "PROD-API-F-0001", "--why", "Attempt escape."],
            role="writer",
            run_id="run-1",
        )
        assert res.exit_code == 1
        assert "Traceback" not in res.stderr

    outside_src = tmp_path / "outside.py"
    outside_src.write_text("def secret() -> int:\n    return 1\n", encoding="utf-8")
    link_src = ws.source_dir / "products/sample_product/backend/link.py"
    link_src.symlink_to(outside_src)

    for bad_pin in ("app:../outside.py#secret", "app:products/sample_product/backend/link.py#secret"):
        res = ws.run(propose_args(pin=bad_pin, quote="return 1"), role="writer", run_id="run-1")
        assert res.exit_code == 1
        assert "Traceback" not in res.stderr


def test_cli_file_flags_reject_traversal_symlinks_missing_and_non_utf8_diffs(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    real_patch = tmp_path / "real.patch"
    real_patch.write_text("diff --git a/src/ingest/limits.rs b/src/ingest/limits.rs\n", encoding="utf-8")
    link_patch = tmp_path / "link.patch"
    link_patch.symlink_to(real_patch)
    bin_patch = tmp_path / "binary.patch"
    bin_patch.write_bytes(b"\xff\xfe\x00\x01")

    for bad_diff in (str(tmp_path / "missing.patch"), str(link_patch), str(bin_patch), "../real.patch"):
        chk = ws.run(["check", "--repo", "app", "--commit", "c2", "--diff", bad_diff], role="judge")
        assert chk.exit_code == 1 and "Traceback" not in chk.stderr

    bad_env_ws = with_env(ws, {"FACTS_DIFF": str(tmp_path / "missing.patch")})
    exp = bad_env_ws.run(["export", "--out", str(tmp_path / "out.json")], role="writer", run_id="run-1")
    assert exp.exit_code == 1 and "not found" in exp.stderr.lower()

    form = write_staged_form(tmp_path / "form.json", run_id="run-f")
    link_form = tmp_path / "link-form.json"
    link_form.symlink_to(form)
    for bad_staged in (str(link_form), "../form.json"):
        ver = ws.run(["verify", "run-f", "--staged", bad_staged], role="server")
        assert ver.exit_code == 1 and "Traceback" not in ver.stderr
        stl = ws.run(["settle", "run-f", "--pr", "1", "--merged", "--staged", bad_staged], role="server")
        assert stl.exit_code == 1 and "Traceback" not in stl.stderr

    out_target = tmp_path / "target.json"
    out_target.write_text("{}", encoding="utf-8")
    out_link = tmp_path / "out-link.json"
    out_link.symlink_to(out_target)
    for bad_out in ("../escape.json", str(out_link)):
        res = ws.run(["export", "--out", bad_out], role="writer", run_id="run-1")
        assert res.exit_code == 1 and "Traceback" not in res.stderr


def test_stdin_enforces_byte_and_batch_item_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = given_workspace(tmp_path)
    monkeypatch.setattr(limits, "MAX_STDIN_BYTES", 64)
    big_stdin = json.dumps({"verdicts": [{"claimId": "CLM-001", "verdict": "clear", "reason": "x" * 100}]})
    res_bytes = ws.run(["groom", "--stdin"], role="judge", stdin_text=big_stdin)
    assert res_bytes.exit_code == 2 and "exceeds" in res_bytes.stderr.lower()

    monkeypatch.setattr(limits, "MAX_STDIN_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(limits, "MAX_STDIN_BATCH_ITEMS", 2)
    many_items = json.dumps(
        {
            "bindings": [
                {"line": 7, "codes": ["PROD-API-F-0001"], "why": "one"},
                {"line": 9, "codes": ["PROD-API-F-0002"], "why": "two"},
                {"line": 11, "codes": ["PROD-PY-F-0001"], "why": "three"},
            ]
        }
    )
    res_items = ws.run(["bind", OVERVIEW_PAGE, "--run", "r1", "--stdin"], role="writer", stdin_text=many_items)
    assert res_items.exit_code == 2 and "exceeds" in res_items.stderr.lower()


@pytest.mark.parametrize("bad_limit", ["0", "-5", "201"])
def test_query_enforces_limit_bounds_and_slices_long_text(tmp_path: Path, bad_limit: str) -> None:
    ws = given_workspace(tmp_path)
    bad = ws.run(["query", "SessionQueryRunner", "--limit", bad_limit])
    assert bad.exit_code == 2

    long_query = "SessionQueryRunner " + ("padding " * 2000)
    ok = ws.run_json(["query", long_query, "--limit", "5"])
    assert ok["matches"][0]["code"] == "PROD-API-F-0003"


def test_export_enforces_max_facts_change_bytes_and_file_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = given_workspace(tmp_path)
    out_file = tmp_path / "oversized.json"
    monkeypatch.setattr(limits, "MAX_FACTS_CHANGE_BYTES", 32)
    res = ws.run(["export", "--out", str(out_file)], role="writer", run_id="run-1")
    assert res.exit_code == 1
    assert "exceeds" in res.stderr.lower()
    assert not out_file.exists()

    monkeypatch.setattr(limits, "MAX_FACTS_CHANGE_BYTES", 25 * 1024 * 1024)
    monkeypatch.setattr(limits, "MAX_FACTS_FILE_BYTES", 16)
    runs_dir = ws.facts_dir.parent / ".git" / "facts-runs" / "sample-product"
    runs_dir.mkdir(parents=True, exist_ok=True)
    staged_with_big_file = StagedFactsChange(
        version=1,
        product="sample-product",
        run_id="run-bigfile",
        files=(
            StagedFilePatch(
                path="facts/repos.yml",
                status="modified",
                content_b64=base64.b64encode(b"x" * 64).decode("ascii"),
            ),
        ),
    )
    dump_staged_change(staged_with_big_file, runs_dir / "run-bigfile.json")
    res_file = ws.run(["export", "--out", str(tmp_path / "bigfile.json")], role="writer", run_id="run-bigfile")
    assert res_file.exit_code == 1
    assert "exceeds" in res_file.stderr.lower()


def test_multiple_new_structural_bindings_settle_without_overwriting_each_other(tmp_path: Path) -> None:
    sandbox = given_workspace(tmp_path / "sandbox")
    line_a = append_docs(sandbox, "## Retention overview")
    line_b = append_docs(sandbox, "The following sections explain retention settings in detail.")
    sandbox.run_json(
        [
            "bind",
            OVERVIEW_PAGE,
            "--line",
            str(line_a),
            "--structural",
            "--why",
            "Opens the retention section.",
            "--rule",
            "heading-rule",
        ],
        role="writer",
        run_id="run-struct",
    )
    sandbox.run_json(
        [
            "bind",
            OVERVIEW_PAGE,
            "--line",
            str(line_b),
            "--structural",
            "--why",
            "Introduces the retention subsections.",
        ],
        role="writer",
        run_id="run-struct",
    )
    staged = tmp_path / "run-struct.json"
    sandbox.run_json(["export", "--out", str(staged)], role="writer", run_id="run-struct")

    server = clean_server_from(sandbox, tmp_path / "server")
    settled = server.run_json(
        ["settle", "run-struct", "--pr", "33", "--merged", "--staged", str(staged)], role="server"
    )
    assert settled["skipped"] == []

    docsmap = read_docsmap(server)
    assert len(docsmap["pages"]) == 1
    piece_a = docsmap_piece_at(server, line_a)
    piece_b = docsmap_piece_at(server, line_b)
    assert piece_a["state"] == "structural" and piece_a["claimCodes"] == []
    assert piece_a["why"] == "Opens the retention section." and piece_a["rule"] == "heading-rule"
    assert piece_b["state"] == "structural" and piece_b["claimCodes"] == []
    assert piece_b["why"] == "Introduces the retention subsections."


def test_check_relocation_walk_skips_symlinks_and_binary_files(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    outside_dir = tmp_path / "outside-src"
    outside_dir.mkdir()
    (outside_dir / "moved.py").write_text(
        'def list_legacy_syncs(team_id: int) -> list[str]:\n    return [f"sync-{team_id}"]\n', encoding="utf-8"
    )
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    (ws.source_dir / "products/sample_product/backend/link_dir").symlink_to(outside_dir)
    (ws.source_dir / "products/sample_product/backend/blob.bin").write_bytes(b"\xff\xfe\x00\x01")

    checked = ws.run_json(["check", "--repo", "app", "--commit", "c2"], role="judge")
    assert [f["code"] for f in checked["facts"]["gone"]] == ["PROD-PY-F-0001"]
    assert checked["facts"]["relocated"] == []


def test_zipapp_bundle_includes_all_runtime_modules_and_excludes_builder_and_tests(tmp_path: Path) -> None:
    source_dir = Path(build_facts_cli.__file__).resolve().parent
    yaml_dir = Path(yaml.__file__).resolve().parent
    bundle = tmp_path / "facts"
    build_facts_cli.build_bundle(source_dir=source_dir, yaml_source=yaml_dir, output=bundle)

    with zipfile.ZipFile(bundle, "r") as zf:
        names = set(zf.namelist())
    expected_runtime = {f"facts_cli/{p.name}" for p in source_dir.glob("*.py") if p.name != "build_facts_cli.py"}
    assert expected_runtime <= names
    assert "facts_cli/build_facts_cli.py" not in names
    assert not any(name.startswith("facts_cli/tests/") for name in names)


def test_retire_rejects_self_replacement_and_snapshots_updating_baseline(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path / "ws"))
    orig_row = next(r for r in read_fact_rows(ws) if r["fact_code"] == "PROD-PY-F-0001")
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json(["check", "--repo", "app", "--commit", "c2"], role="judge")

    self_rep = ws.run(
        ["retire", "PROD-PY-F-0001", "--reason", "Self replace.", "--replaced-by", "PROD-PY-F-0001"],
        role="writer",
        run_id="run-self",
    )
    assert self_rep.exit_code == 1 and "must:unknown-fact" in self_rep.stderr

    ws.run_json(
        [
            "edit",
            "PROD-PY-F-0001",
            "--summary",
            "Moved to links helper temporarily.",
            "--pin",
            LINKS_PIN,
            "--quote",
            LINKS_QUOTE,
        ],
        role="writer",
        run_id="run-upd-ret",
    )
    ret_out = ws.run_json(
        ["retire", "PROD-PY-F-0001", "--reason", "Legacy sync removed."],
        role="writer",
        run_id="run-upd-ret",
    )
    assert ret_out["prevState"] == "gone"

    replace_docs_text(ws, "Configure legacy syncs from the Syncs endpoint.\n", "")
    ws.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--removed", "--why", "Removed legacy sync paragraph."],
        role="writer",
        run_id="run-upd-ret",
    )
    staged_path = tmp_path / "run-upd-ret.json"
    ws.run_json(["export", "--out", str(staged_path)], role="writer", run_id="run-upd-ret")
    staged_form = load_staged_change(staged_path)
    assert len(staged_form.retired) == 1
    staged_ret = staged_form.retired[0]
    assert staged_ret.prev_state.value == "gone"
    assert staged_ret.prev_summary == orig_row["claim"]
    assert staged_ret.prev_pins[0].path == "products/sample_product/backend/legacy_sync.py"

    ver = ws.run_json(["verify", "run-upd-ret", "--staged", str(staged_path)], role="server")
    assert ver["ok"] is True
    settled = ws.run_json(
        ["settle", "run-upd-ret", "--pr", "41", "--merged", "--staged", str(staged_path)],
        role="server",
    )
    assert settled["skipped"] == []
    assert any(f["code"] == "PROD-PY-F-0001" and f["to"] == "retired" for f in settled["facts"])


def _given_gone_legacy_server(tmp_path: Path, name: str) -> tuple[SampleWorkspace, Path]:
    ws = given_workspace(tmp_path / name)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    replace_docs_text(ws, "Configure legacy syncs from the Syncs endpoint.\n", "")
    return ws, tmp_path / f"{name}.json"


def test_settle_merged_handles_duplicate_retirement_and_replaced_by_edge_cases(tmp_path: Path) -> None:
    ws_dup, form_dup = _given_gone_legacy_server(tmp_path, "dup")
    ret_entry = {"code": "PROD-PY-F-0001", "prevState": "gone", "reason": "Removed legacy sync."}
    rem_entry = {"claimId": "CLM-003", "why": "Removed legacy sync paragraph."}
    write_staged_form(form_dup, run_id="r-dup", retired=[ret_entry, ret_entry], removed_claims=[rem_entry])
    settled_dup = ws_dup.run_json(
        ["settle", "r-dup", "--pr", "51", "--merged", "--staged", str(form_dup)], role="server"
    )
    assert {"rule": "must:duplicate", "target": "PROD-PY-F-0001"} in settled_dup["skipped"]
    assert [f["code"] for f in settled_dup["facts"]] == ["PROD-PY-F-0001"]

    ws_d37, form_d37 = _given_gone_legacy_server(tmp_path, "d37")
    ws_d37 = given_new_code(ws_d37)
    bad_prop = {
        "code": "PROD-API-F-0099",
        "surface": "api",
        "summary": "Missing quote proposal.",
        "pins": [
            pin_dict(
                repo="app",
                path="src/ingest/limits.rs",
                symbol="MAX_BATCH_BYTES",
                quote="DOES_NOT_EXIST",
                text="pub const MAX_BATCH_BYTES: usize = 5_000_000;\n",
            )
        ],
    }
    ret_skipped_prop = {**ret_entry, "replacedBy": "PROD-API-F-0099"}
    write_staged_form(
        form_d37, run_id="r-d37", proposed=[bad_prop], retired=[ret_skipped_prop], removed_claims=[rem_entry]
    )
    settled_d37 = ws_d37.run_json(
        ["settle", "r-d37", "--pr", "52", "--merged", "--staged", str(form_d37)], role="server"
    )
    assert {"rule": "must:quote-in-symbol", "target": "PROD-API-F-0099"} in settled_d37["skipped"]
    assert {"rule": "must:unknown-fact", "target": "PROD-PY-F-0001"} in settled_d37["skipped"]
    assert settled_d37["facts"] == []
    assert any(r["fact_code"] == "PROD-PY-F-0001" for r in read_fact_rows(ws_d37))

    for tag, bad_repl in (("unknown", "PROD-API-F-9999"), ("self", "PROD-PY-F-0001")):
        ws_bad, form_bad = _given_gone_legacy_server(tmp_path, f"bad-{tag}")
        write_staged_form(
            form_bad,
            run_id=f"r-{tag}",
            retired=[{**ret_entry, "replacedBy": bad_repl}],
            removed_claims=[rem_entry],
        )
        settled_bad = ws_bad.run_json(
            ["settle", f"r-{tag}", "--pr", "53", "--merged", "--staged", str(form_bad)], role="server"
        )
        assert {"rule": "must:unknown-fact", "target": "PROD-PY-F-0001"} in settled_bad["skipped"]
        assert settled_bad["facts"] == []
        assert any(r["fact_code"] == "PROD-PY-F-0001" for r in read_fact_rows(ws_bad))

    ws_ret, form_ret = _given_gone_legacy_server(tmp_path, "already-ret")
    (ws_ret.source_dir / "src/ingest/limits.rs").unlink()
    replace_docs_text(ws_ret, "Batch requests support payloads up to 5 MB by default.\n", "")
    write_staged_form(
        form_ret,
        run_id="r-ret-target",
        retired=[
            {"code": "PROD-API-F-0002", "prevState": "gone", "reason": "Limits removed."},
            {**ret_entry, "replacedBy": "PROD-API-F-0002"},
        ],
        removed_claims=[{"claimId": "CLM-002", "why": "Removed limits doc."}, rem_entry],
    )
    settled_ret = ws_ret.run_json(
        ["settle", "r-ret-target", "--pr", "54", "--merged", "--staged", str(form_ret)], role="server"
    )
    assert {"rule": "must:unknown-fact", "target": "PROD-PY-F-0001"} in settled_ret["skipped"]
    assert [f["code"] for f in settled_ret["facts"]] == ["PROD-API-F-0002"]
    assert any(r["fact_code"] == "PROD-PY-F-0001" for r in read_fact_rows(ws_ret))


def test_bind_removed_preserves_prev_state_for_existing_and_drops_same_run_claims(tmp_path: Path) -> None:
    ws_new = given_workspace(tmp_path / "same-run-new")
    new_line = append_docs(ws_new, "Temporary batching note added during this run.")
    bound = ws_new.run_json(
        ["bind", OVERVIEW_PAGE, "--line", str(new_line), "--codes", "PROD-API-F-0001", "--why", "Temp note."],
        role="writer",
        run_id="run-drop-new",
    )
    new_cid = bound["claimId"]
    replace_docs_text(ws_new, "\nTemporary batching note added during this run.\n", "\n")
    ws_new.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", new_cid, "--removed", "--why", "Dropped temporary note."],
        role="writer",
        run_id="run-drop-new",
    )
    staged_new = tmp_path / "run-drop-new.json"
    ws_new.run_json(["export", "--out", str(staged_new)], role="writer", run_id="run-drop-new")
    staged_new_form = load_staged_change(staged_new)
    assert staged_new_form.bindings == ()
    assert staged_new_form.removed_claims == ()
    assert all(new_cid not in p.get("claimCodes", []) for pg in read_docsmap(ws_new)["pages"] for p in pg["pieces"])

    server_new = clean_server_from(ws_new, tmp_path / "server-new")
    ver_new = server_new.run_json(["verify", "run-drop-new", "--staged", str(staged_new)], role="server")
    assert ver_new["ok"] is True

    ws_exist = given_workspace(tmp_path / "existing-rem")
    replace_docs_text(ws_exist, "Configure legacy syncs from the Syncs endpoint.\n", "")
    ws_exist.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--removed", "--why", "Removed legacy sync doc."],
        role="writer",
        run_id="run-exist-rem",
    )
    piece = docsmap_piece_for_claim(ws_exist, "CLM-003")
    assert piece["pendingRunId"] == "run-exist-rem"
    assert piece["prevState"] == "fresh"

    staged_exist = tmp_path / "run-exist-rem.json"
    ws_exist.run_json(["export", "--out", str(staged_exist)], role="writer", run_id="run-exist-rem")
    ver_exist = ws_exist.run_json(["verify", "run-exist-rem", "--staged", str(staged_exist)], role="server")
    assert ver_exist["ok"] is True
    settled_exist = ws_exist.run_json(
        ["settle", "run-exist-rem", "--pr", "61", "--merged", "--staged", str(staged_exist)], role="server"
    )
    assert settled_exist["skipped"] == []
    assert settled_exist["removedClaims"] == ["CLM-003"]


def test_verify_export_reject_bad_retirements_and_settle_blocks_chained_retire(tmp_path: Path) -> None:
    ws, dup_form = _given_gone_legacy_server(tmp_path, "verify-ret")
    (ws.source_dir / "src/ingest/limits.rs").unlink()
    replace_docs_text(ws, "Batch requests support payloads up to 5 MB by default.\n", "")
    ret_a = {"code": "PROD-PY-F-0001", "prevState": "gone", "reason": "Removed legacy sync."}
    ret_b = {"code": "PROD-API-F-0002", "prevState": "gone", "reason": "Removed limits."}
    rem_a = {"claimId": "CLM-003", "why": "Removed legacy sync doc."}
    rem_b = {"claimId": "CLM-002", "why": "Removed limits doc."}

    write_staged_form(dup_form, run_id="r-vdup", retired=[ret_a, ret_a], removed_claims=[rem_a])
    chain_form = write_staged_form(
        tmp_path / "chain.json",
        run_id="r-vchain",
        retired=[{**ret_a, "replacedBy": "PROD-API-F-0002"}, ret_b],
        removed_claims=[rem_a, rem_b],
    )
    unk_form = write_staged_form(
        tmp_path / "unk.json",
        run_id="r-vunk",
        retired=[{**ret_a, "replacedBy": "PROD-API-F-9999"}],
        removed_claims=[rem_a],
    )

    v_dup = ws.run(["verify", "r-vdup", "--staged", str(dup_form)], role="server")
    assert v_dup.exit_code == 1 and "must:duplicate" in v_dup.stderr
    v_chain = ws.run(["verify", "r-vchain", "--staged", str(chain_form)], role="server")
    assert v_chain.exit_code == 1 and "must:unknown-fact" in v_chain.stderr
    v_unk = ws.run(["verify", "r-vunk", "--staged", str(unk_form)], role="server")
    assert v_unk.exit_code == 1 and "must:unknown-fact" in v_unk.stderr

    runs_dir = ws.facts_dir.parent / ".git" / "facts-runs" / "sample-product"
    runs_dir.mkdir(parents=True, exist_ok=True)
    for run_id, src_form, token in (
        ("r-vdup", dup_form, "must:duplicate"),
        ("r-vchain", chain_form, "must:unknown-fact"),
    ):
        (runs_dir / f"{run_id}.json").write_text(src_form.read_text(encoding="utf-8"), encoding="utf-8")
        exp = ws.run(["export", "--out", str(tmp_path / f"out-{run_id}.json")], role="writer", run_id=run_id)
        assert exp.exit_code == 1 and token in exp.stderr

    settled = ws.run_json(["settle", "r-vchain", "--pr", "71", "--merged", "--staged", str(chain_form)], role="server")
    assert {"rule": "must:unknown-fact", "target": "PROD-PY-F-0001"} in settled["skipped"]
    assert [f["code"] for f in settled["facts"]] == ["PROD-API-F-0002"]
    assert any(r["fact_code"] == "PROD-PY-F-0001" for r in read_fact_rows(ws))
    assert (
        validate_register_completeness(load_register(ws.facts_dir, "sample-product"), docs_dir=ws.docs_dir).ok is True
    )


def test_bind_line_shift_after_removal_and_settle_preserves_heading_path_and_unique_piece_ids(tmp_path: Path) -> None:
    sandbox = given_new_code(given_workspace(tmp_path / "sandbox"))
    (sandbox.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    sandbox.run_json(["check", "--repo", "app", "--commit", "c2"], role="judge")
    sandbox.run_json(
        ["retire", "PROD-PY-F-0001", "--reason", "Removed legacy sync."], role="writer", run_id="run-shift"
    )
    prop = sandbox.run_json(propose_args(summary="Resolves trace links."), role="writer", run_id="run-shift")

    # Deleting CLM-003 (line 11) shifts CLM-004 from line 13 up to line 11; new paragraphs land on lines 13 and 15.
    replace_docs_text(sandbox, "Configure legacy syncs from the Syncs endpoint.\n\n", "")
    line_new = append_docs(sandbox, "Open trace links directly from batch spans.")
    line_struct = append_docs(sandbox, "See the links guide for full trace routing details.")
    assert line_new == 13 and line_struct == 15

    sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--removed", "--why", "Legacy sync removed."],
        role="writer",
        run_id="run-shift",
    )
    bound_new = sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--line", "13", "--codes", prop["code"], "--why", "Documents trace links."],
        role="writer",
        run_id="run-shift",
    )
    sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--line", "15", "--structural", "--why", "Cross-reference transition."],
        role="writer",
        run_id="run-shift",
    )
    # Trying to bind shifted CLM-004's actual new line (11) without --claim still refuses overlap.
    overlap = sandbox.run(
        ["bind", OVERVIEW_PAGE, "--line", "11", "--codes", "PROD-API-F-0003", "--why", "Overlap check."],
        role="writer",
        run_id="run-shift",
    )
    assert overlap.exit_code == 1 and "must:new-on-existing-text" in overlap.stderr

    staged = tmp_path / "run-shift.json"
    sandbox.run_json(["export", "--out", str(staged)], role="writer", run_id="run-shift")
    assert load_staged_change(staged).version == STAGED_CHANGE_FORMAT_VERSION

    server = clean_server_from(
        sandbox,
        tmp_path / "server",
        source_paths=("products/sample_product/backend/links.py",),
    )
    (server.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    server.env["FACTS_DIFF"] = sandbox.env["FACTS_DIFF"]
    ver = server.run_json(["verify", "run-shift", "--staged", str(staged)], role="server")
    assert ver["ok"] is True

    settled = server.run_json(["settle", "run-shift", "--pr", "88", "--merged", "--staged", str(staged)], role="server")
    assert settled["skipped"] == []

    overview = read_docsmap(server)["pages"][0]
    piece_ids = [p["id"] for p in overview["pieces"]]
    assert len(piece_ids) == len(set(piece_ids)), piece_ids
    assert docsmap_piece_for_claim(server, "CLM-004")["lines"] == [11, 11]
    settled_new = docsmap_piece_for_claim(server, bound_new["claimId"])
    assert settled_new["lines"] == [13, 13]
    assert settled_new["headingPath"] == "Events and limits"
    settled_struct = docsmap_piece_at(server, 15)
    assert settled_struct["state"] == "structural"
    assert settled_struct["headingPath"] == "Events and limits"


def test_cli_flags_json_after_subcommand_global_run_id_require_run_id_and_role_rejected(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()

    # --json accepted both before and after subcommand.
    after_q = ws.run(["query", "SessionQueryRunner", "--json"])
    assert after_q.exit_code == 0 and json.loads(after_q.stdout)["matches"][0]["code"] == "PROD-API-F-0003"
    after_chk = ws.run(["check", "--repo", "app", "--commit", "c2", "--json"], role="judge")
    assert after_chk.exit_code == 0 and json.loads(after_chk.stdout)["facts"]["gone"][0]["code"] == "PROD-PY-F-0001"

    # --role flag is rejected with exit 2.
    bad_role = ws.run(["--role", "judge", "check", "--repo", "app"], role="writer")
    assert bad_role.exit_code == 2 and "--role" in bad_role.stderr.lower()

    # retire and bind require --run / --run-id / FACTS_RUN_ID via CLI.
    no_run_ret = ws.run(["retire", "PROD-PY-F-0001", "--reason", "Missing run."], role="writer")
    assert no_run_ret.exit_code == 2 and "requires --run or FACTS_RUN_ID" in no_run_ret.stderr
    no_run_bind = ws.run(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--removed", "--why", "Missing run."], role="writer"
    )
    assert no_run_bind.exit_code == 2 and "requires --run or FACTS_RUN_ID" in no_run_bind.stderr

    # Global --run-id before subcommand is NOT clobbered by subcommand --run default.
    ret_global = ws.run(
        ["--run-id", "run-global", "retire", "PROD-PY-F-0001", "--reason", "Deleted.", "--json"], role="writer"
    )
    assert ret_global.exit_code == 0 and json.loads(ret_global.stdout)["state"] == "retired"
    replace_docs_text(ws, "Configure legacy syncs from the Syncs endpoint.\n\n", "")
    bind_global = ws.run(
        [
            "--run-id",
            "run-global",
            "bind",
            OVERVIEW_PAGE,
            "--claim",
            "CLM-003",
            "--removed",
            "--why",
            "Deleted.",
            "--json",
        ],
        role="writer",
    )
    assert bind_global.exit_code == 0 and json.loads(bind_global.stdout)["pendingRunId"] == "run-global"
    staged_file = ws.facts_dir.parent / ".git" / "facts-runs" / "sample-product" / "run-global.json"
    staged_form = load_staged_change(staged_file)
    assert len(staged_form.retired) == 1 and len(staged_form.removed_claims) == 1


def test_export_relative_out_resolves_against_cwd_not_facts_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    ws.run_json(propose_args(summary="Resolves trace links."), role="writer", run_id="run-rel")
    monkeypatch.chdir(ws.docs_dir)

    out = ws.run_json(["export", "--out", ".git/facts-change.json"], role="writer", run_id="run-rel")
    expected = (ws.docs_dir / ".git" / "facts-change.json").resolve()
    assert Path(out["out"]).resolve() == expected
    assert expected.is_file()
    assert not (ws.facts_dir.parent / ".git" / "facts-change.json").exists()


def test_check_and_judge_preserve_per_product_commits_without_clobbering_repos_yml(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.facts_dir / "repos.yml").write_text(
        "app:\n  repo: acme/app\n  commit: stale_global_sha\nother:\n  repo: acme/other\n  commit: other_keep\n",
        encoding="utf-8",
    )
    orig = (ws.source_dir / "src/ingest/validator.rs").read_text(encoding="utf-8")
    (ws.source_dir / "src/ingest/validator.rs").write_text(
        orig.replace("!payload.is_empty()", "payload.len() >= 1"), encoding="utf-8"
    )
    ws.run_json(["check", "--repo", "app", "--commit", "prod_sha_1"], role="judge")

    repos_after = yaml.safe_load((ws.facts_dir / "repos.yml").read_text(encoding="utf-8"))
    assert repos_after["app"]["commit"] == "stale_global_sha"
    assert repos_after["other"]["commit"] == "other_keep"
    assert read_docsmap(ws)["pins"]["app"] == "prod_sha_1"

    ws.run_json(["judge", "CLM-001", "--clear", "--reason", "Behavior unchanged."], role="judge")
    f1 = next(r for r in read_fact_rows(ws) if r["fact_code"] == "PROD-API-F-0001")
    assert json.loads(f1["pin_json"])["commit"] == "prod_sha_1"


def test_help_text_surfaces_stage_permissions_pin_format_and_bind_why(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    top_help = ws.run(["--help"])
    assert top_help.exit_code == 0
    for token in ("FACTS_STAGE", "writer:", "judge:", "server:"):
        assert token in top_help.stdout

    for sub in ("propose", "edit"):
        sub_help = ws.run([sub, "--help"])
        assert sub_help.exit_code == 0
        assert "<repo>:<path>#<symbol>" in sub_help.stdout
        assert "1:1" in sub_help.stdout

    bind_help = ws.run(["bind", "--help"])
    assert bind_help.exit_code == 0
    assert "--why" in bind_help.stdout and "required" in bind_help.stdout.lower()


def test_parallel_register_lock_serializes_concurrent_propose_subprocesses(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    exp_patch = add_source_file(ws, EXPORTS_PATH, EXPORTS_PY)
    ws = given_new_code(ws, extra_patches=[exp_patch])
    bundle = tmp_path / "facts"
    build_facts_cli.build_bundle(
        source_dir=Path(build_facts_cli.__file__).resolve().parent,
        yaml_source=Path(yaml.__file__).resolve().parent,
        output=bundle,
    )
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        **ws.env,
        "FACTS_STAGE": "writer",
        "FACTS_RUN_ID": "run-par",
    }
    cmd_a = [
        "/usr/bin/python3",
        "-I",
        "-S",
        str(bundle),
        "propose",
        "--surface",
        "api",
        "--summary",
        "Resolves trace links.",
        "--pin",
        LINKS_PIN,
        "--quote",
        LINKS_QUOTE,
        "--json",
    ]
    cmd_b = [
        "/usr/bin/python3",
        "-I",
        "-S",
        str(bundle),
        "propose",
        "--surface",
        "api",
        "--summary",
        "Exports report rows.",
        "--pin",
        EXPORTS_PIN,
        "--quote",
        EXPORTS_QUOTE,
        "--json",
    ]
    p1 = subprocess.Popen(cmd_a, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen(cmd_b, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2

    code1 = json.loads(out1)["code"]
    code2 = json.loads(out2)["code"]
    assert code1 != code2
    reg = load_register(ws.facts_dir, "sample-product")
    assert {code1, code2} <= set(reg.facts)
    staged_file = ws.facts_dir.parent / ".git" / "facts-runs" / "sample-product" / "run-par.json"
    assert {p.code for p in load_staged_change(staged_file).proposed} == {code1, code2}
