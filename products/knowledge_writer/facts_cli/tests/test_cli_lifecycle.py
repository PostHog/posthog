"""Lifecycle, role-separation, batch `--stdin`, and negative validation tests for `facts`."""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
from unittest.mock import patch

import yaml

from products.knowledge_writer.facts_cli.codes import load_register, validate_register_completeness
from products.knowledge_writer.facts_cli.schema import ClaimState, FactState

from .conftest import (
    LINKS_PATH,
    LINKS_PIN,
    LINKS_PY,
    LINKS_QUOTE,
    LINKS_SYMBOL,
    OVERVIEW_PAGE,
    SampleWorkspace,
    append_docs,
    assert_refused,
    change_source_file,
    clone_workspace,
    contest,
    docsmap_piece_with_text,
    given_new_code,
    given_workspace,
    make_piece,
    pin_dict,
    propose_args,
    read_codes_file,
    read_fact_rows,
    register_snapshot,
    replace_docs_text,
    skip_entry,
    sync_merged_changes,
    write_staged_form,
)

LIMIT_SENTENCE_5MB = "Batch requests support payloads up to 5 MB by default."
LIMIT_SENTENCE_12MB = "Batch requests support payloads up to 12 MB by default."
LEGACY_SENTENCE = "Configure legacy syncs from the Syncs endpoint."


def _remove_legacy_claim(ws: SampleWorkspace, run_id: str) -> None:
    replace_docs_text(ws, LEGACY_SENTENCE + "\n\n", "")
    ws.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--removed", "--why", "The legacy sync endpoint is gone."],
        role="writer",
        run_id=run_id,
    )


def _drift_limit_patch(ws: SampleWorkspace) -> str:
    return change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 12_000_000;\n")


def _drift_limit_to_12mb(ws: SampleWorkspace, tmp_path: Path) -> Path:
    patch_file = tmp_path / "limits.patch"
    patch_file.write_text(_drift_limit_patch(ws))
    return patch_file


def _rebind_limit_sentence_to_12mb(ws: SampleWorkspace, run_id: str) -> dict:
    replace_docs_text(ws, LIMIT_SENTENCE_5MB, LIMIT_SENTENCE_12MB)
    return ws.run_json(
        [
            "bind",
            OVERVIEW_PAGE,
            "--claim",
            "CLM-002",
            "--codes",
            "PROD-API-F-0002",
            "--why",
            "States the new 12 MB cap.",
        ],
        role="writer",
        run_id=run_id,
    )


def test_query_filters_by_surface_state_and_limit(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    out = ws.run_json("query 'session_key runner' --surface api --limit 3")
    top = out["matches"][0]
    assert top["code"] == "PROD-API-F-0003"
    assert top["state"] == "fresh" and top["surface"] == "api" and top["flag"] is None
    assert top["pins"][0]["symbol"] == "SessionQueryRunner"

    human = ws.run("query 'session_key runner' --state fresh")
    assert human.exit_code == 0 and "PROD-API-F-0003" in human.stdout


def test_impact_returns_pages_claims_and_seams(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    data = ws.run_json("impact PROD-API-F-0002")
    assert data["pages"][0]["page"] == "contents/docs/sample-product/overview.mdx"
    assert [c["claimId"] for c in data["pages"][0]["claims"]] == ["CLM-002"]
    assert data["seams"] == [
        {"product": "billing", "code": "BIL-API-F-0001", "summary": "Meters ingested batch units for billing."}
    ]


def test_recheck_promotes_only_after_last_stale_claim_clears(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    docsmap_path = ws.facts_dir / "data" / "sample-product.docsmap.json"
    docsmap = json.loads(docsmap_path.read_text())
    docsmap["pages"][0]["pieces"].append(
        make_piece(
            piece_id="sample-product/overview#p6",
            claim_codes=["CLM-005"],
            line=8,
            end_line=8,
            text="Every `$batch_item` payload must be non-empty.",
            facts=["PROD-API-F-0001"],
        )
    )
    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n")

    orig = (ws.source_dir / "src/ingest/validator.rs").read_text()
    (ws.source_dir / "src/ingest/validator.rs").write_text(orig.replace("!payload.is_empty()", "payload.len() >= 1"))
    chk = ws.run_json("check --repo app --commit 4317d9ad", role="judge")
    assert [f["code"] for f in chk["facts"]["recheck"]] == ["PROD-API-F-0001"]
    assert set(chk["claims"]["stale"]) == {"CLM-001", "CLM-005"}

    j1 = ws.run_json("judge CLM-001 --clear --reason 'First claim holds.'", role="judge")
    assert j1["refreshedFacts"] == []
    j2 = ws.run_json("judge CLM-005 --clear --reason 'Last claim holds.'", role="judge")
    assert j2["refreshedFacts"] == ["PROD-API-F-0001"]


def test_stale_fact_never_auto_refreshes_on_judge_clear(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    chk = ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    assert [f["code"] for f in chk["facts"]["stale"]] == ["PROD-API-F-0002"]

    judged = ws.run_json("judge CLM-002 --clear --reason 'Testing stale non-promotion.'", role="judge")
    assert judged["refreshedFacts"] == []
    matches = ws.run_json("query MAX_BATCH_BYTES --state stale", role="judge")["matches"]
    assert [m["code"] for m in matches] == ["PROD-API-F-0002"]


def test_writer_propose_edit_bind_export_and_settle_merged(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws = given_new_code(ws, extra_patches=[patch_file.read_text()])
    ws.run_json(["check", "--repo", "app", "--commit", "332cb4ac", "--diff", ws.env["FACTS_DIFF"]], role="judge")
    ws.run_json("judge CLM-002 --contradicted --reason 'Limit raised to 12 MB.'", role="judge")

    edited = ws.run_json(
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
    assert edited["state"] == "updating" and edited["affectedClaims"] == ["CLM-002"]

    prop = ws.run_json(propose_args(), role="writer", run_id="run-1")
    assert prop["code"] == "PROD-API-F-0011"

    line = append_docs(ws, "Open trace links directly from batch spans.")
    assert line == 15
    bound = ws.run_json(
        [
            "bind",
            OVERVIEW_PAGE,
            "--line",
            "15",
            "--codes",
            "PROD-API-F-0011",
            "--why",
            "Describes the new trace link resolver.",
        ],
        role="writer",
        run_id="run-1",
    )
    _rebind_limit_sentence_to_12mb(ws, "run-1")
    out_file = tmp_path / "register-repo" / ".git" / "facts-change.json"
    ws.run_json(["export", "--out", str(out_file)], role="writer", run_id="run-1")

    settled = ws.run_json(["settle", "run-1", "--pr", "42", "--merged", "--staged", str(out_file)], role="server")
    assert settled["codeReferencedHash"] == "332cb4ac"
    assert {"code": "PROD-API-F-0011", "from": "proposed", "to": "fresh"} in settled["facts"]
    assert {"claimId": bound["claimId"], "from": "unbound", "to": "fresh"} in settled["claims"]


def test_settle_closed_records_run_and_leaves_ledger_unchanged(tmp_path: Path) -> None:
    sandbox = given_workspace(tmp_path / "sandbox")
    patch_file = _drift_limit_to_12mb(sandbox, tmp_path)
    sandbox = given_new_code(sandbox, extra_patches=[patch_file.read_text()])
    sandbox.run_json(
        ["check", "--repo", "app", "--commit", "332cb4ac", "--diff", sandbox.env["FACTS_DIFF"]], role="judge"
    )
    sandbox.run_json("judge CLM-002 --contradicted --reason 'Raised to 12 MB.'", role="judge")
    server = clone_workspace(sandbox, tmp_path / "server")
    before = register_snapshot(server)

    sandbox.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-close",
    )
    sandbox.run_json(propose_args(), role="writer", run_id="run-close")
    _rebind_limit_sentence_to_12mb(sandbox, "run-close")
    out_file = tmp_path / "staged.json"
    sandbox.run_json(["export", "--out", str(out_file)], role="writer", run_id="run-close")

    closed = server.run_json(
        ["settle", "run-close", "--pr", "99", "--closed", "--staged", str(out_file)], role="server"
    )
    assert closed["codeReferencedHash"] is None
    assert closed["facts"] == [] and closed["claims"] == []
    assert register_snapshot(server) == before
    settled_runs = read_codes_file(server)["settledRuns"]
    assert settled_runs["run-close"]["outcome"] == "closed" and settled_runs["run-close"]["pr"] == 99


@pytest.mark.parametrize(
    "role, cmd",
    [
        ("writer", "judge CLM-001 --clear --reason self"),
        ("writer", "groom CLM-004 --clear --reason self"),
        ("writer", "check --repo app"),
        ("writer", "settle run-1 --pr 1 --merged --staged x.json"),
        ("judge", "propose --run r1 --surface api --summary x --pin app:a.py#f --quote x"),
        ("judge", "edit PROD-API-F-0001 --run r1 --summary x"),
        ("judge", "retire PROD-PY-F-0001 --force --reason x"),
        ("judge", "export --run r1 --out out.json"),
        ("judge", "settle run-1 --pr 1 --merged --staged x.json"),
        ("server", "propose --run r1 --surface api --summary x --pin app:a.py#f --quote x"),
        ("server", "judge CLM-001 --clear --reason self"),
    ],
)
def test_role_separation_blocks_forbidden_commands(tmp_path: Path, role: str, cmd: str) -> None:
    ws = given_workspace(tmp_path)
    res = ws.run_as(role, cmd)
    assert res.exit_code == 1 and res.stderr != ""


def test_stdin_batch_groom(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    mdx = ws.docs_dir / "contents/docs/sample-product/overview.mdx"
    mdx.write_text(
        mdx.read_text().replace(
            "Groups batch items by `$session_key` during query execution.",
            "Groups batch items together by `$session_key` session property.",
        )
    )
    chk = ws.run_json("check --repo docs --commit 7bc901e2", role="judge")
    assert chk["claims"]["unverifiedHuman"] == ["CLM-004"]

    out = ws.run_json(
        "groom --stdin",
        role="judge",
        stdin_text=json.dumps({"verdicts": [{"claimId": "CLM-004", "verdict": "clear", "reason": "Matches code."}]}),
    )
    assert out["verdicts"][0]["state"] == "fresh"


def test_stdin_batch_propose_edit_and_bind(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws = given_new_code(ws, extra_patches=[patch_file.read_text()])
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", ws.env["FACTS_DIFF"]], role="judge")

    prop = ws.run_json(
        "propose --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "facts": [
                    {
                        "surface": "api",
                        "summary": "Resolves span IDs to trace links.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "products/sample_product/backend/links.py",
                                "symbol": "resolve_trace_link",
                                "quote": LINKS_QUOTE,
                            }
                        ],
                    }
                ]
            }
        ),
    )
    minted = prop["facts"][0]["code"]

    edited = ws.run_json(
        "edit --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "edits": [
                    {
                        "code": "PROD-API-F-0002",
                        "summary": "Caps batch payload at 12 MB.",
                        "pins": [
                            {
                                "repo": "app",
                                "path": "src/ingest/limits.rs",
                                "symbol": "MAX_BATCH_BYTES",
                                "quote": "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
                            }
                        ],
                    }
                ]
            }
        ),
    )
    assert edited["edits"][0]["state"] == "updating"

    assert append_docs(ws, "Retention follows the product retention spec.") == 15
    bound = ws.run_json(
        "bind contents/docs/sample-product/overview.mdx --run r-batch --stdin",
        role="writer",
        stdin_text=json.dumps(
            {
                "bindings": [
                    {"line": 15, "prose": "spec#retention", "why": "Points readers to the retention spec."},
                    {
                        "claimId": "CLM-001",
                        "codes": ["PROD-API-F-0001", minted],
                        "why": "Validation now also resolves trace links.",
                    },
                ]
            }
        ),
    )
    assert bound["bindings"][0]["state"] == "prose-backed"
    assert [b["why"] for b in bound["bindings"]] == [
        "Points readers to the retention spec.",
        "Validation now also resolves trace links.",
    ]
    assert bound["bindings"][1]["pendingRunId"] == "r-batch"


def test_export_excludes_unrelated_contradicted_claims(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    ws.run_json("judge CLM-002 --contradicted --reason 'Touched by run-a.'", role="judge")
    ws.run_json("judge CLM-004 --contradicted --reason 'Unrelated run contradiction.'", role="judge")

    ws.run_json(
        [
            "edit",
            "PROD-API-F-0002",
            "--summary",
            "Caps at 12 MB.",
            "--pin",
            "app:src/ingest/limits.rs#MAX_BATCH_BYTES",
            "--quote",
            "pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        ],
        role="writer",
        run_id="run-a",
    )
    _rebind_limit_sentence_to_12mb(ws, "run-a")
    staged_path = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_path)], role="writer", run_id="run-a")

    staged_json = json.loads(staged_path.read_text())
    assert staged_json["staged"]["contradicted_claims"] == ["CLM-002"]

    ws.run_json(["settle", "run-a", "--pr", "10", "--merged", "--staged", str(staged_path)], role="server")
    reg = load_register(ws.facts_dir, "sample-product")
    assert reg.claims["CLM-002"].state == ClaimState.FRESH
    assert reg.claims["CLM-004"].state == ClaimState.CONTRADICTED


def test_settle_merged_drops_the_removed_claim_of_a_retired_fact_and_passes_completeness(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit deadbeef", role="judge")

    server_copy = tmp_path / "server-checkout"
    shutil.copytree(tmp_path / "register-repo", server_copy / "register-repo")
    shutil.copytree(ws.docs_dir, server_copy / "docs")
    shutil.copytree(ws.source_dir, server_copy / "app")

    ws.run_json("retire PROD-PY-F-0001 --reason 'Removed sync module.'", role="writer", run_id="run-ret")
    _remove_legacy_claim(ws, "run-ret")
    staged_path = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged_path)], role="writer", run_id="run-ret")

    server_ws = SampleWorkspace(
        root=server_copy,
        facts_dir=server_copy / "register-repo" / "facts",
        docs_dir=server_copy / "docs",
        source_dir=server_copy / "app",
        env={
            "FACTS_PRODUCT": "sample-product",
            "FACTS_REPO_DIR": str(server_copy / "register-repo"),
            "DOCS_REPO_DIR": str(server_copy / "docs"),
            "SOURCE_REPO_DIR": str(server_copy / "app"),
        },
    )
    # The merged page no longer holds the removed sentence.
    replace_docs_text(server_ws, LEGACY_SENTENCE + "\n\n", "")
    settled = server_ws.run_json(
        ["settle", "run-ret", "--pr", "12", "--merged", "--staged", str(staged_path)], role="server"
    )
    assert settled["removedClaims"] == ["CLM-003"]

    reg = load_register(server_ws.facts_dir, "sample-product")
    assert "CLM-003" not in reg.claims
    assert validate_register_completeness(reg, docs_dir=server_ws.docs_dir).ok is True


def test_edit_rejects_fresh_proposed_retired_and_absent_gone_facts(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    assert ws.run_as("writer", "edit PROD-API-F-0001 --summary 'Reject fresh.'", run_id="r1").exit_code == 1
    assert ws.run_as("writer", "edit PROD-API-F-0010 --summary 'Reject retired.'", run_id="r1").exit_code == 1

    prop = ws.run_json(propose_args(summary="New fact."), role="writer", run_id="r1")
    assert ws.run_as("writer", f"edit {prop['code']} --summary 'Reject proposed.'", run_id="r1").exit_code == 1

    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit c2", role="judge")
    absent_gone = ws.run_as("writer", "edit PROD-PY-F-0001 --summary 'Reject absent gone.'", run_id="r1")
    assert_refused(absent_gone, "quote-in-symbol")


def test_groom_and_judge_enforce_allowed_claim_states(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert ws.run_as("judge", "groom CLM-001 --clear --reason 'Fresh not allowed'").exit_code == 1

    patch_file = _drift_limit_to_12mb(ws, tmp_path)
    ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_file)], role="judge")
    assert ws.run_as("judge", "groom CLM-002 --clear --reason 'Stale not allowed'").exit_code == 1

    ws.run_json("judge CLM-002 --contradicted --reason 'Contradicted'", role="judge")
    assert ws.run_as("judge", "groom CLM-002 --clear --reason 'Contradicted not allowed'").exit_code == 1

    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Deleted'")
    assert ws.run_as("judge", "groom CLM-003 --clear --reason 'Unbound not allowed'").exit_code == 1
    assert ws.run_as("judge", "judge CLM-003 --clear --reason 'Unbound not allowed'").exit_code == 1

    mdx = ws.docs_dir / "contents/docs/sample-product/overview.mdx"
    mdx.write_text(
        mdx.read_text().replace(
            "Groups batch items by `$session_key` during query execution.",
            "Groups batch items together via `$session_key` session key.",
        )
    )
    ws.run_json("check --repo docs --commit d2", role="judge")
    assert ws.run_as("judge", "judge CLM-004 --clear --reason 'Must use groom for human edit'").exit_code == 1


def test_retire_and_settle_use_real_utc_date(tmp_path: Path) -> None:
    sandbox = given_new_code(given_workspace(tmp_path / "sandbox"))
    (sandbox.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    sandbox.run_json("check --repo app --commit c2", role="judge")
    server_merged = clone_workspace(sandbox, tmp_path / "server-merged")
    server_closed = clone_workspace(sandbox, tmp_path / "server-closed")
    before_closed = register_snapshot(server_closed)
    fake_now = datetime(2028, 5, 19, 14, 30, tzinfo=timezone.utc)  # noqa: UP017

    with patch("products.knowledge_writer.facts_cli.check_cmd.datetime", create=True) as mock_dt:
        mock_dt.now.return_value = fake_now
        sandbox.run_json("retire PROD-PY-F-0001 --reason 'Removed sync'", role="writer", run_id="r-date")
        _remove_legacy_claim(sandbox, "r-date")
        sandbox.run_json(propose_args(summary="Proposed helper."), role="writer", run_id="r-date")
        staged = tmp_path / "staged.json"
        sandbox.run_json(["export", "--out", str(staged)], role="writer", run_id="r-date")

        sync_merged_changes(sandbox, server_merged)
        server_merged.run_json(["settle", "r-date", "--pr", "77", "--merged", "--staged", str(staged)], role="server")
        server_closed.run_json(["settle", "r-date", "--pr", "78", "--closed", "--staged", str(staged)], role="server")

    merged_codes = yaml.safe_load((server_merged.facts_dir / "data" / "sample-product.codes.yml").read_text())
    dates = {item["code"]: item["date"] for item in merged_codes["retiredLeaves"]}
    assert dates["PROD-PY-F-0001"] == "2028-05-19"
    assert merged_codes["settledRuns"]["r-date"]["settledAt"].startswith("2028-05-19")

    assert register_snapshot(server_closed) == before_closed
    closed_codes = read_codes_file(server_closed)
    assert closed_codes["settledRuns"]["r-date"]["outcome"] == "closed"
    assert closed_codes["settledRuns"]["r-date"]["settledAt"].startswith("2028-05-19")


def test_settle_blocks_replay_and_missing_facts(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    ws.run_json(propose_args(summary="New fact."), role="writer", run_id="run-once")
    staged = tmp_path / "staged.json"
    ws.run_json(["export", "--out", str(staged)], role="writer", run_id="run-once")

    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--merged", "--staged", str(staged)]).exit_code == 0
    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--closed", "--staged", str(staged)]).exit_code == 1
    assert ws.run_as("server", ["settle", "run-once", "--pr", "55", "--merged", "--staged", str(staged)]).exit_code == 1

    validator_rs = (ws.source_dir / "src/ingest/validator.rs").read_text()
    bad_staged = tmp_path / "missing-fact.json"
    bad_staged.write_text(
        json.dumps(
            {
                "version": 1,
                "product": "sample-product",
                "run_id": "run-ghost",
                "branch_outcome": "facts_only",
                "staged": {
                    "proposed": [],
                    "updating": [
                        {
                            "code": "PROD-API-F-9999",
                            "prevState": "fresh",
                            "prevSummary": "",
                            "prevPins": [],
                            "summary": "Validates batch items.",
                            "pins": [
                                pin_dict(
                                    path="src/ingest/validator.rs",
                                    symbol="validate_batch",
                                    quote='let event_tag = "$batch_item";',
                                    text=validator_rs,
                                )
                            ],
                            "affectedClaims": [],
                        }
                    ],
                    "retired": [],
                    "bindings": [],
                    "contradicted_claims": [],
                },
                "files": [],
            }
        )
    )
    assert_refused(ws.run_as("server", ["verify", "run-ghost", "--staged", str(bad_staged)]), "unknown-fact")
    live_before = read_fact_rows(ws)
    settled = ws.run_json(["settle", "run-ghost", "--pr", "56", "--merged", "--staged", str(bad_staged)], role="server")
    assert settled["skipped"] == [skip_entry("unknown-fact", "PROD-API-F-9999")]
    assert read_fact_rows(ws, "PROD-API-F-9999") == []
    assert read_fact_rows(ws) == live_before


def test_retire_fails_closed_when_repo_unmapped_or_source_dir_missing(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    assert ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Symbol still live'", run_id="r1").exit_code == 1

    missing_env = {"SOURCE_REPO_DIR": str(tmp_path / "nonexistent-source")}
    assert (
        ws.run(
            "retire PROD-PY-F-0001 --reason 'Missing source dir'", role="writer", run_id="r1", extra_env=missing_env
        ).exit_code
        == 1
    )

    py_shard = ws.facts_dir / "facts" / "sample-product" / "py.jsonl"
    row = json.loads(py_shard.read_text())
    row["repo"] = "unmapped-sdk"
    py_shard.write_text(json.dumps(row) + "\n")
    assert ws.run_as("writer", "retire PROD-PY-F-0001 --reason 'Unmapped repo'", run_id="r1").exit_code == 1


def test_settle_closed_drops_staged_retirement_and_leaves_ledger_unchanged(tmp_path: Path) -> None:
    sandbox = given_workspace(tmp_path / "sandbox")
    (sandbox.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    sandbox.run_json("check --repo app --commit c2", role="judge")
    sandbox = given_new_code(sandbox)
    server = clone_workspace(sandbox, tmp_path / "server")
    before = register_snapshot(server)

    prop = sandbox.run_json(propose_args(summary="Replacement sync helper."), role="writer", run_id="r-close")
    sandbox.run_json(
        ["retire", "PROD-PY-F-0001", "--replaced-by", prop["code"], "--reason", "Deleted in source."],
        role="writer",
        run_id="r-close",
    )
    sandbox.run_json(
        ["bind", OVERVIEW_PAGE, "--claim", "CLM-003", "--codes", prop["code"], "--why", "Points at the replacement."],
        role="writer",
        run_id="r-close",
    )
    contest(sandbox, "claim-unchanged", "CLM-003", "The sentence holds for the replacement.", run_id="r-close")
    staged = tmp_path / "staged.json"
    sandbox.run_json(["export", "--out", str(staged)], role="writer", run_id="r-close")

    closed = server.run_json(["settle", "r-close", "--pr", "88", "--closed", "--staged", str(staged)], role="server")
    assert closed["codeReferencedHash"] is None
    assert closed["facts"] == [] and closed["claims"] == []
    assert register_snapshot(server) == before
    assert read_codes_file(server)["settledRuns"]["r-close"]["outcome"] == "closed"

    reg = load_register(server.facts_dir, "sample-product")
    assert "PROD-PY-F-0001" not in reg.retired
    assert reg.facts["PROD-PY-F-0001"].state == FactState.GONE
    assert reg.claims["CLM-003"].state == ClaimState.STALE
    assert validate_register_completeness(reg, docs_dir=server.docs_dir).ok is True


@pytest.mark.parametrize(
    "bad_argv, bad_stdin, role, expected_exit, expected_keyword",
    [
        (["unknown-cmd"], None, None, 2, "unknown-cmd"),
        (["propose", "--bogus-flag"], None, None, 2, "--bogus-flag"),
        (["--role", "judge", "check", "--repo", "app"], None, "writer", 2, "--role"),
        (["query", "test", "--state", "not-a-state"], None, None, 2, "not-a-state"),
        (["judge", "CLM-001", "--clear", "--contradicted", "--reason", "x"], None, None, 2, "--contradicted"),
        (["propose", "--run", "r1", "--stdin"], "{invalid-json", "writer", 2, "json"),
        (
            [
                "propose",
                "--run",
                "r1",
                "--surface",
                "api",
                "--summary",
                "Missing quote",
                "--pin",
                LINKS_PIN,
                "--quote",
                "MISSING_VERBATIM_QUOTE",
            ],
            None,
            "writer",
            1,
            "must:quote-in-symbol",
        ),
    ],
)
def test_usage_errors_exit_2_and_validation_errors_exit_1(
    tmp_path: Path,
    bad_argv: list[str],
    bad_stdin: str | None,
    role: str | None,
    expected_exit: int,
    expected_keyword: str,
) -> None:
    # The new code and its diff are in place, so the missing quote is the only thing wrong with the proposal.
    ws = given_new_code(given_workspace(tmp_path))
    res = ws.run(bad_argv, role=role, stdin_text=bad_stdin)
    assert res.exit_code == expected_exit
    assert expected_keyword in res.stderr.lower()


def test_judge_clear_rejects_contradicted_and_prose_backed_without_promoting_recheck(tmp_path: Path) -> None:
    ws = given_workspace(tmp_path)
    docsmap_path = ws.facts_dir / "data" / "sample-product.docsmap.json"
    docsmap = json.loads(docsmap_path.read_text())
    docsmap["pages"][0]["pieces"].append(
        make_piece(
            piece_id="sample-product/overview#p-prose",
            claim_codes=["CLM-005"],
            line=13,
            end_line=13,
            text="Conceptual guidance backed by prose reference.",
            state="prose-backed",
        )
    )
    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n")

    orig = (ws.source_dir / "src/ingest/validator.rs").read_text()
    (ws.source_dir / "src/ingest/validator.rs").write_text(orig.replace("!payload.is_empty()", "payload.len() >= 1"))
    ws.run_json("check --repo app --commit c2", role="judge")
    assert load_register(ws.facts_dir, "sample-product").facts["PROD-API-F-0001"].state == FactState.RECHECK

    ws.run_json("judge CLM-001 --contradicted --reason 'Behavior changed'", role="judge")
    res_contra = ws.run_as("judge", "judge CLM-001 --clear --reason 'Attempt to bypass writer'")
    assert res_contra.exit_code == 1

    reg_after_contra = load_register(ws.facts_dir, "sample-product")
    assert reg_after_contra.claims["CLM-001"].state == ClaimState.CONTRADICTED
    assert reg_after_contra.facts["PROD-API-F-0001"].state == FactState.RECHECK

    res_prose = ws.run_as("judge", "judge CLM-005 --clear --reason 'Attempt clear on prose-backed'")
    assert res_prose.exit_code == 1
    reg_after_prose = load_register(ws.facts_dir, "sample-product")
    assert reg_after_prose.claims["CLM-005"].state == ClaimState.PROSE_BACKED
    assert reg_after_prose.facts["PROD-API-F-0001"].state == FactState.RECHECK


def test_settle_merged_skips_a_binding_to_a_fact_retired_after_export(tmp_path: Path) -> None:
    bind_sentence = "Configure legacy syncs directly from the Syncs endpoint."
    sandbox = given_workspace(tmp_path / "bind-sandbox")
    assert append_docs(sandbox, bind_sentence) == 15
    bound = sandbox.run_json(
        [
            "bind",
            OVERVIEW_PAGE,
            "--line",
            "15",
            "--codes",
            "PROD-PY-F-0001",
            "--why",
            "Restates the legacy sync endpoint.",
        ],
        role="writer",
        run_id="r-bind",
    )
    staged_bind = tmp_path / "staged-bind.json"
    sandbox.run_json(["export", "--out", str(staged_bind)], role="writer", run_id="r-bind")

    ws = given_workspace(tmp_path / "server")
    (ws.source_dir / "products/sample_product/backend/legacy_sync.py").unlink()
    ws.run_json("check --repo app --commit c2", role="judge")
    ws.run_json(["retire", "PROD-PY-F-0001", "--reason", "Removed sync"], role="writer", run_id="r-retire")
    _remove_legacy_claim(ws, "r-retire")
    staged_retire = tmp_path / "staged-retire.json"
    ws.run_json(["export", "--out", str(staged_retire)], role="writer", run_id="r-retire")
    assert (
        ws.run_as("server", ["settle", "r-retire", "--pr", "90", "--merged", "--staged", str(staged_retire)]).exit_code
        == 0
    )

    # The r-bind pull request's sentence is on the merged page, but the fact it cites is now retired.
    append_docs(ws, bind_sentence)
    # The merged pull request is still settled; only the binding to the retired fact is skipped.
    settled = ws.run_json(["settle", "r-bind", "--pr", "91", "--merged", "--staged", str(staged_bind)], role="server")
    assert settled["skipped"] == [skip_entry("unreconciled-fact", bound["claimId"])]
    assert docsmap_piece_with_text(ws, bind_sentence)["state"] == "unbound"
    assert (
        validate_register_completeness(load_register(ws.facts_dir, "sample-product"), docs_dir=ws.docs_dir).ok is True
    )


def test_settle_merged_cascade_skips_binding_citing_a_skipped_proposal(tmp_path: Path) -> None:
    ws = given_new_code(given_workspace(tmp_path))
    sentence = "Open trace links directly from batch spans."
    line = append_docs(ws, sentence)
    bad_proposal = {
        "code": "PROD-API-F-0011",
        "surface": "api",
        "summary": "Resolves span IDs to trace links.",
        "flag": None,
        "pins": [
            pin_dict(
                path=LINKS_PATH,
                symbol=LINKS_SYMBOL,
                quote="def resolve_trace_link(span: int) -> int:",
                text=LINKS_PY,
            )
        ],
    }
    dependent_binding = {
        "claimId": "CLM-005",
        "page": OVERVIEW_PAGE,
        "line": line,
        "prevState": "unbound",
        "prevCodes": [],
        "codes": ["PROD-API-F-0011"],
        "proseRef": None,
        "text": sentence,
        "existedBeforeRun": False,
        "why": "Describes trace links.",
    }
    form = write_staged_form(
        tmp_path / "cascade.json",
        run_id="run-cascade",
        proposed=[bad_proposal],
        bindings=[dependent_binding],
    )

    settled = ws.run_json(["settle", "run-cascade", "--pr", "92", "--merged", "--staged", str(form)], role="server")
    assert skip_entry("quote-in-symbol", "PROD-API-F-0011") in settled["skipped"]
    assert skip_entry("unreconciled-fact", "CLM-005") in settled["skipped"]
    assert read_fact_rows(ws, "PROD-API-F-0011") == []
    piece = docsmap_piece_with_text(ws, sentence)
    assert piece["state"] == "unbound" and piece["facts"] == []
    assert (
        validate_register_completeness(load_register(ws.facts_dir, "sample-product"), docs_dir=ws.docs_dir).ok is True
    )
