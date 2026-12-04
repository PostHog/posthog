"""Rules for impact: a changed fact reaches the claims of every fact linked to it, downstream and upstream, with the path."""

from __future__ import annotations

from pathlib import Path

from .conftest import (
    BATCHING_GUIDE_PAGE,
    BILLING_PAGE,
    LIMIT_GUARD_PAGE,
    OVERVIEW_PAGE,
    PING_PAGE,
    PONG_PAGE,
    PROGRESS_PAGE,
    QUOTA_FLOOR_PAGE,
    QUOTA_FLOOR_PATH,
    QUOTA_FLOOR_PY,
    QUOTA_PLAN_PAGE,
    QUOTA_REPORT_PAGE,
    QUOTA_REPORT_PATH,
    QUOTA_REPORT_PY,
    SYNCS_PAGE,
    SampleWorkspace,
    change_source_file,
    docsmap_piece_for_claim,
    given_linked_workspace,
    given_procedure_workspace,
    write_patch,
)

LIMIT_OVERRIDE_PAGE = "contents/docs/sample-product/limit-override.mdx"
STORE_TOKEN = "store:config:MAX_BATCH_BYTES"
EVENT_TOKEN = "event:sync_chunk_planned"
DOWN = "downstream"
UP = "upstream"
DOWNSTREAM_OF_LIMIT = {
    ("CLM-101", DOWN): ["PROD-API-F-0002", STORE_TOKEN, "PROD-PY-F-0101"],
    ("CLM-102", DOWN): ["PROD-API-F-0002", STORE_TOKEN, "PROD-PY-F-0101", EVENT_TOKEN, "PROD-UI-F-0101"],
    ("CLM-107", DOWN): ["PROD-API-F-0002", STORE_TOKEN, "PROD-PY-F-0104"],
    ("CLM-201", DOWN): ["PROD-API-F-0002", STORE_TOKEN, "BIL-API-F-0001"],
}
REACHED_FROM_CHUNKER = {
    ("CLM-102", DOWN): ["PROD-PY-F-0101", EVENT_TOKEN, "PROD-UI-F-0101"],
    ("CLM-002", UP): ["PROD-PY-F-0101", STORE_TOKEN, "PROD-API-F-0002"],
    ("CLM-104", UP): ["PROD-PY-F-0101", STORE_TOKEN, "PROD-PY-F-0103"],
}
QUOTA_FLOOR_REF = "ref:zorblat_quota_floor"
QUOTA_PLAN_REF = "ref:zorblat_quota_plan"
REACHED_FROM_QUOTA_FLOOR = {
    ("CLM-111", UP): ["PROD-PY-F-0110", QUOTA_FLOOR_REF, "PROD-PY-F-0111"],
    ("CLM-112", UP): ["PROD-PY-F-0110", QUOTA_FLOOR_REF, "PROD-PY-F-0111", QUOTA_PLAN_REF, "PROD-PY-F-0112"],
}


def _hits(out: dict) -> dict[tuple[str, str], list[str]]:
    """Map (claim id, direction) to its `via`. A claim is listed at most once per direction."""
    hits = [((c["claimId"], c["direction"]), c["via"]) for page in out["pages"] for c in page["claims"]]
    assert len({key for key, _ in hits}) == len(hits), hits
    return dict(hits)


def _reached(checked: dict) -> dict[tuple[str, str], tuple[str, list[str]]]:
    reached = [((c["claimId"], c["direction"]), (c["product"], c["via"])) for c in checked["claims"]["reached"]]
    assert len({key for key, _ in reached}) == len(reached), reached
    return dict(reached)


def _check(ws: SampleWorkspace, *patches: str) -> dict:
    patch_path = write_patch(ws, "change.patch", *patches)
    return ws.run_json(["check", "--repo", "app", "--commit", "c2", "--diff", str(patch_path)], role="judge")


# --- Through ports ---


def test_impact_follows_ports_downstream_and_explains_each_hit(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    [chunker] = [m for m in ws.run_json(["query", "Plans sync chunks"])["matches"] if m["code"] == "PROD-PY-F-0101"]
    assert len(chunker["pins"]) == 1

    out = ws.run_json("impact PROD-API-F-0002")
    assert {p["page"]: p["product"] for p in out["pages"]} == {
        OVERVIEW_PAGE: "sample-product",
        SYNCS_PAGE: "sample-product",
        PROGRESS_PAGE: "sample-product",
        LIMIT_GUARD_PAGE: "sample-product",
        BILLING_PAGE: "billing",
    }
    assert _hits(out) == {("CLM-002", ""): ["PROD-API-F-0002"], **DOWNSTREAM_OF_LIMIT}


def test_impact_from_a_middle_fact_walks_both_ways_but_not_to_siblings(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    out = ws.run_json("impact PROD-PY-F-0101")
    assert sorted(p["page"] for p in out["pages"]) == sorted(
        [SYNCS_PAGE, PROGRESS_PAGE, OVERVIEW_PAGE, LIMIT_OVERRIDE_PAGE]
    )
    assert _hits(out) == {("CLM-101", ""): ["PROD-PY-F-0101"], **REACHED_FROM_CHUNKER}


def test_impact_of_a_handler_walks_upstream_to_every_producer(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    out = ws.run_json("impact PROD-UI-F-0101")
    assert _hits(out) == {
        ("CLM-102", ""): ["PROD-UI-F-0101"],
        ("CLM-101", UP): ["PROD-UI-F-0101", EVENT_TOKEN, "PROD-PY-F-0101"],
        ("CLM-002", UP): ["PROD-UI-F-0101", EVENT_TOKEN, "PROD-PY-F-0101", STORE_TOKEN, "PROD-API-F-0002"],
        ("CLM-104", UP): ["PROD-UI-F-0101", EVENT_TOKEN, "PROD-PY-F-0101", STORE_TOKEN, "PROD-PY-F-0103"],
    }


def test_impact_through_a_port_cycle_terminates_and_lists_each_claim_once_per_direction(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    out = ws.run_json("impact PROD-UI-F-0102")
    assert sorted(p["page"] for p in out["pages"]) == sorted([PING_PAGE, PONG_PAGE])
    assert _hits(out) == {
        ("CLM-105", ""): ["PROD-UI-F-0102"],
        ("CLM-106", DOWN): ["PROD-UI-F-0102", "event:sync_ping", "PROD-UI-F-0103"],
        ("CLM-106", UP): ["PROD-UI-F-0102", "event:sync_pong", "PROD-UI-F-0103"],
    }


def test_check_makes_every_claim_downstream_of_a_changed_fact_stale(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    checked = _check(ws, change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 1;\n"))
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0002"]
    assert _reached(checked) == {
        key: ("billing" if key[0] == "CLM-201" else "sample-product", via) for key, via in DOWNSTREAM_OF_LIMIT.items()
    }
    assert docsmap_piece_for_claim(ws, "CLM-201", product="billing")["state"] == "stale"
    for claim_id in ("CLM-002", "CLM-101", "CLM-102", "CLM-107"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "stale", claim_id
    for claim_id in ("CLM-103", "CLM-104", "CLM-105", "CLM-106"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "fresh", claim_id


def test_check_from_a_middle_fact_marks_both_directions_stale_and_spares_siblings(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)
    chunker = "products/sample_product/backend/chunker.py"
    new_body = "def plan_chunks(total_bytes: int) -> int:\n    return total_bytes // batch_limit() + 2\n"

    checked = _check(ws, change_source_file(ws, chunker, new_body))
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-PY-F-0101"]
    assert _reached(checked) == {key: ("sample-product", via) for key, via in REACHED_FROM_CHUNKER.items()}
    for claim_id in ("CLM-101", "CLM-102", "CLM-002", "CLM-104"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "stale", claim_id
    for claim_id in ("CLM-103", "CLM-107"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "fresh", claim_id
    assert docsmap_piece_for_claim(ws, "CLM-201", product="billing")["state"] == "fresh"


# --- Through code references ---


def test_check_reaches_every_caller_of_a_changed_symbol_by_reference(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    checked = _check(ws, change_source_file(ws, QUOTA_FLOOR_PATH, QUOTA_FLOOR_PY.replace("max(n, 1)", "max(n, 2)")))
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-PY-F-0110"]
    assert _reached(checked) == {key: ("sample-product", via) for key, via in REACHED_FROM_QUOTA_FLOOR.items()}
    for claim_id in ("CLM-110", "CLM-111", "CLM-112"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "stale", claim_id
    for claim_id in ("CLM-113", "CLM-114"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "fresh", claim_id


def test_check_does_not_reach_what_a_changed_caller_calls(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    new_body = QUOTA_REPORT_PY.replace('return f"quota:{planned}"', 'return f"quota:{planned + 1}"')
    checked = _check(ws, change_source_file(ws, QUOTA_REPORT_PATH, new_body))
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-PY-F-0112"]
    assert checked["claims"]["reached"] == []
    for claim_id in ("CLM-110", "CLM-111"):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "fresh", claim_id


def test_impact_reaches_every_caller_of_a_symbol_by_reference(tmp_path: Path) -> None:
    ws = given_linked_workspace(tmp_path)

    out = ws.run_json("impact PROD-PY-F-0110")
    assert sorted(p["page"] for p in out["pages"]) == sorted([QUOTA_FLOOR_PAGE, QUOTA_PLAN_PAGE, QUOTA_REPORT_PAGE])
    assert _hits(out) == {("CLM-110", ""): ["PROD-PY-F-0110"], **REACHED_FROM_QUOTA_FLOOR}


# --- Through procedures and use cases ---

EXPECTED_BATCHING_PROCEDURE = {
    "code": "PROD-API-PR-01",
    "id": "api-configure-batch-limits",
    "sectionKey": "sec-batch-limits",
    "goal": "Configure batch payload size limits.",
    "via": ["PROD-API-F-0002", "proc:PROD-API-PR-01"],
}
EXPECTED_BATCHING_PROCEDURE_2 = {
    "code": "PROD-API-PR-02",
    "id": "api-validate-batch-cap",
    "sectionKey": "sec-batch-limits",
    "goal": "Validate incoming payloads against the batch size limit.",
    "via": ["PROD-API-F-0002", "proc:PROD-API-PR-02"],
}
EXPECTED_BATCHING_USE_CASE = {
    "code": "UC-1",
    "key": "uc-batch-ingestion",
    "goal": "Configure batch ingestion payload limits.",
    "liveDocPages": ["/docs/sample-product/guides/batching", "/docs/sample-product/overview"],
    "via": ["PROD-API-F-0002", "proc:PROD-API-PR-01", "uc:UC-1"],
}
PROCEDURE_VIA = ["PROD-API-F-0002", "proc:PROD-API-PR-01", "uc:UC-1"]
PROCEDURE_REACHED_CLAIMS = ("CLM-001", "CLM-003", "CLM-004", "CLM-120")


def test_impact_traverses_fact_to_procedure_use_case_and_guide_page(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)

    out = ws.run_json("impact PROD-API-F-0002")
    assert out["procedures"] == [EXPECTED_BATCHING_PROCEDURE, EXPECTED_BATCHING_PROCEDURE_2]
    assert out["useCases"] == [EXPECTED_BATCHING_USE_CASE]
    assert {p["page"]: p["product"] for p in out["pages"]} == {
        OVERVIEW_PAGE: "sample-product",
        BATCHING_GUIDE_PAGE: "sample-product",
    }
    assert _hits(out) == {
        ("CLM-002", ""): ["PROD-API-F-0002"],
        **{(cid, "procedure"): PROCEDURE_VIA for cid in PROCEDURE_REACHED_CLAIMS},
    }


def test_check_marks_claims_reached_through_procedures_and_use_cases_stale(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)

    checked = _check(ws, change_source_file(ws, "src/ingest/limits.rs", "pub const MAX_BATCH_BYTES: usize = 1;\n"))
    assert [f["code"] for f in checked["facts"]["stale"]] == ["PROD-API-F-0002"]
    assert checked["procedures"] == [EXPECTED_BATCHING_PROCEDURE, EXPECTED_BATCHING_PROCEDURE_2]
    assert checked["useCases"] == [EXPECTED_BATCHING_USE_CASE]
    assert _reached(checked) == {
        (cid, "procedure"): ("sample-product", PROCEDURE_VIA) for cid in PROCEDURE_REACHED_CLAIMS
    }
    for claim_id in ("CLM-002", *PROCEDURE_REACHED_CLAIMS):
        assert docsmap_piece_for_claim(ws, claim_id)["state"] == "stale", claim_id
    assert docsmap_piece_for_claim(ws, "CLM-121")["state"] == "fresh"


def test_impact_returns_no_procedures_when_fact_is_not_in_any_procedure(tmp_path: Path) -> None:
    ws = given_procedure_workspace(tmp_path)

    out = ws.run_json("impact PROD-PY-F-0001")
    assert out["procedures"] == []
    assert out["useCases"] == []
    assert [p["page"] for p in out["pages"]] == [OVERVIEW_PAGE]
    assert _hits(out) == {("CLM-003", ""): ["PROD-PY-F-0001"]}
