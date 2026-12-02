"""Generic register and repository fixtures (`sample-product`, `PROD-API-F-0001`, `CLM-001`) for `facts_cli` tests."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import yaml

from products.knowledge_writer.facts_cli.rules import (
    CONTESTABLE_RULES as CONTESTABLE_RULES,
    RULES as RULES,
    RuleLevel as RuleLevel,
)

from .helpers_forms import (
    COUNT_ITEMS_QUOTE as COUNT_ITEMS_QUOTE,
    COUNT_ITEMS_RS as COUNT_ITEMS_RS,
    EXPORTS_PATH as EXPORTS_PATH,
    EXPORTS_PIN as EXPORTS_PIN,
    EXPORTS_PY as EXPORTS_PY,
    EXPORTS_QUOTE as EXPORTS_QUOTE,
    EXPORTS_SYMBOL as EXPORTS_SYMBOL,
    HAS_ITEMS_RS as HAS_ITEMS_RS,
    LINKS_PATH as LINKS_PATH,
    LINKS_PIN as LINKS_PIN,
    LINKS_PY as LINKS_PY,
    LINKS_QUOTE as LINKS_QUOTE,
    LINKS_SYMBOL as LINKS_SYMBOL,
    OVERVIEW_PAGE as OVERVIEW_PAGE,
    PRODUCT as PRODUCT,
    REPEATED_LINE as REPEATED_LINE,
    SampleWorkspace as SampleWorkspace,
    _init_docs_repo,
    add_claim_fact as add_claim_fact,
    add_docsmap_piece as add_docsmap_piece,
    add_second_pin as add_second_pin,
    add_source_file as add_source_file,
    advance_docs_base as advance_docs_base,
    append_docs as append_docs,
    append_to_source_file as append_to_source_file,
    assert_refused as assert_refused,
    change_source_file as change_source_file,
    clone_workspace as clone_workspace,
    code_md5 as code_md5,
    contest as contest,
    docsmap_piece_at as docsmap_piece_at,
    docsmap_piece_for_claim as docsmap_piece_for_claim,
    docsmap_piece_with_text as docsmap_piece_with_text,
    docsmap_pieces as docsmap_pieces,
    exception as exception,
    file_patch as file_patch,
    git_commit_docs as git_commit_docs,
    git_commit_docs_dir as git_commit_docs_dir,
    given_new_code as given_new_code,
    make_fact_row as make_fact_row,
    make_piece as make_piece,
    pin_dict as pin_dict,
    propose_args as propose_args,
    read_codes_file as read_codes_file,
    read_docsmap as read_docsmap,
    read_fact_rows as read_fact_rows,
    refusal_token as refusal_token,
    refused_at_verify_skipped_at_settle as refused_at_verify_skipped_at_settle,
    register_snapshot as register_snapshot,
    replace_docs_text as replace_docs_text,
    run_server_entry as run_server_entry,
    set_fact_port as set_fact_port,
    skip_entry as skip_entry,
    sync_merged_changes as sync_merged_changes,
    with_env as with_env,
    without_env as without_env,
    write_patch as write_patch,
    write_staged_form as write_staged_form,
)
from .helpers_graph import (
    BATCHING_GUIDE_PAGE as BATCHING_GUIDE_PAGE,
    BILLING_PAGE as BILLING_PAGE,
    BILLING_SENTENCE as BILLING_SENTENCE,
    CHUNK_CACHE_PAGE as CHUNK_CACHE_PAGE,
    LIMIT_GUARD_PAGE as LIMIT_GUARD_PAGE,
    LIMIT_OVERRIDE_PAGE as LIMIT_OVERRIDE_PAGE,
    LINKED_FACTS as LINKED_FACTS,
    PING_PAGE as PING_PAGE,
    PONG_PAGE as PONG_PAGE,
    PROGRESS_PAGE as PROGRESS_PAGE,
    QUOTA_FLOOR_PAGE as QUOTA_FLOOR_PAGE,
    QUOTA_FLOOR_PATH as QUOTA_FLOOR_PATH,
    QUOTA_FLOOR_PY as QUOTA_FLOOR_PY,
    QUOTA_OTHER_PAGE as QUOTA_OTHER_PAGE,
    QUOTA_PLAN_PAGE as QUOTA_PLAN_PAGE,
    QUOTA_REPORT_PAGE as QUOTA_REPORT_PAGE,
    QUOTA_REPORT_PATH as QUOTA_REPORT_PATH,
    QUOTA_REPORT_PY as QUOTA_REPORT_PY,
    QUOTA_SUBSTRING_PAGE as QUOTA_SUBSTRING_PAGE,
    SYNCS_PAGE as SYNCS_PAGE,
    UNRELATED_GUIDE_PAGE as UNRELATED_GUIDE_PAGE,
    LinkedFact as LinkedFact,
    extend_linked_workspace,
    extend_procedure_workspace,
)

__all__ = [
    "BATCHING_GUIDE_PAGE",
    "BILLING_PAGE",
    "BILLING_SENTENCE",
    "CHUNK_CACHE_PAGE",
    "CONTESTABLE_RULES",
    "COUNT_ITEMS_QUOTE",
    "COUNT_ITEMS_RS",
    "EXPORTS_PATH",
    "EXPORTS_PIN",
    "EXPORTS_PY",
    "EXPORTS_QUOTE",
    "EXPORTS_SYMBOL",
    "HAS_ITEMS_RS",
    "LIMIT_GUARD_PAGE",
    "LIMIT_OVERRIDE_PAGE",
    "LINKED_FACTS",
    "LINKS_PATH",
    "LINKS_PIN",
    "LINKS_PY",
    "LINKS_QUOTE",
    "LINKS_SYMBOL",
    "OVERVIEW_PAGE",
    "PING_PAGE",
    "PONG_PAGE",
    "PRODUCT",
    "PROGRESS_PAGE",
    "QUOTA_FLOOR_PAGE",
    "QUOTA_FLOOR_PATH",
    "QUOTA_FLOOR_PY",
    "QUOTA_OTHER_PAGE",
    "QUOTA_PLAN_PAGE",
    "QUOTA_REPORT_PAGE",
    "QUOTA_REPORT_PATH",
    "QUOTA_REPORT_PY",
    "QUOTA_SUBSTRING_PAGE",
    "REPEATED_LINE",
    "RULES",
    "SYNCS_PAGE",
    "UNRELATED_GUIDE_PAGE",
    "LinkedFact",
    "RuleLevel",
    "SampleWorkspace",
    "add_claim_fact",
    "add_docsmap_piece",
    "add_second_pin",
    "add_source_file",
    "advance_docs_base",
    "append_docs",
    "append_to_source_file",
    "assert_refused",
    "change_source_file",
    "clean_server_from",
    "clone_workspace",
    "code_md5",
    "contest",
    "docsmap_piece_at",
    "docsmap_piece_for_claim",
    "docsmap_piece_with_text",
    "docsmap_pieces",
    "exception",
    "file_patch",
    "git_commit_docs",
    "git_commit_docs_dir",
    "given_linked_workspace",
    "given_new_code",
    "given_procedure_workspace",
    "given_workspace",
    "make_fact_row",
    "make_piece",
    "pin_dict",
    "propose_args",
    "read_codes_file",
    "read_docsmap",
    "read_fact_rows",
    "refusal_token",
    "refused_at_verify_skipped_at_settle",
    "register_snapshot",
    "replace_docs_text",
    "run_server_entry",
    "set_fact_port",
    "skip_entry",
    "sync_merged_changes",
    "with_env",
    "without_env",
    "write_patch",
    "write_staged_form",
]


def given_workspace(tmp_path: Path) -> SampleWorkspace:
    facts_repo = tmp_path / "register-repo"
    facts_dir = facts_repo / "facts"
    docs_dir = tmp_path / "docs"
    source_dir = tmp_path / "app"

    for d in (
        facts_dir / "data",
        facts_dir / "outline" / "sample-product",
        facts_dir / "facts" / "sample-product",
        facts_dir / "facts" / "billing",
        facts_dir / "facts" / "alerts",
        facts_repo / ".git",
    ):
        d.mkdir(parents=True, exist_ok=True)

    validator_rs = (
        "pub fn validate_batch(payload: &[u8]) -> bool {\n"
        '    let event_tag = "$batch_item";\n'
        "    !payload.is_empty() && !event_tag.is_empty()\n"
        "}\n"
    )
    limits_rs = "pub const MAX_BATCH_BYTES: usize = 5_000_000;\n"
    session_py = (
        "class SessionQueryRunner:\n"
        "    def group_key(self) -> str:\n"
        '        return "session_key = properties.$session_key"\n'
    )
    sync_py = 'def list_legacy_syncs(team_id: int) -> list[str]:\n    return [f"sync-{team_id}"]\n'

    for rel, content in (
        ("src/ingest/validator.rs", validator_rs),
        ("src/ingest/limits.rs", limits_rs),
        ("src/queries/session_runner.py", session_py),
        ("products/sample_product/backend/legacy_sync.py", sync_py),
    ):
        target = source_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    overview_mdx = (
        "---\n"
        "title: Sample product\n"
        "---\n\n"
        "## Events and limits\n\n"
        "The service validates `$batch_item` properties before ingestion.\n\n"
        "Batch requests support payloads up to 5 MB by default.\n\n"
        "Configure legacy syncs from the Syncs endpoint.\n\n"
        "Groups batch items by `$session_key` during query execution.\n"
    )
    overview_path = docs_dir / "contents/docs/sample-product/overview.mdx"
    overview_path.parent.mkdir(parents=True, exist_ok=True)
    overview_path.write_text(overview_mdx, encoding="utf-8")
    docs_base = _init_docs_repo(docs_dir)

    repos_yml = {
        "app": {"repo": "acme/app", "commit": "base0001"},
        "docs": {"repo": "acme/docs", "commit": "docs0001"},
        "codeReferencedHash": "base0001",
    }
    (facts_dir / "repos.yml").write_text(yaml.safe_dump(repos_yml, sort_keys=False), encoding="utf-8")

    tool_yml = {
        "tool": {"code": "PROD", "name": "Sample Product"},
        "docs_path": "/docs/sample-product",
        "docs_roots": ["contents/docs/sample-product"],
        "repo_prefixes": {"app": ["src/ingest/", "src/queries/", "products/sample_product/"]},
        "excluded_patterns": ["**/tests/**", "**/__tests__/**", "*.test.tsx", "**/migrations/**"],
        "required_seams": ["billing", "alerts"],
        "chapters": ["ch-01-overview"],
    }
    (facts_dir / "outline" / "sample-product" / "tool.yml").write_text(
        yaml.safe_dump(tool_yml, sort_keys=False), encoding="utf-8"
    )
    chapter_yml = {
        "key": "ch-01-overview",
        "code": "PROD-0",
        "title": "Overview",
        "sections": [{"key": "sec-limits", "code": "PROD-0.1", "title": "Events and limits", "refs": []}],
    }
    (facts_dir / "outline" / "sample-product" / "ch-01-overview.yml").write_text(
        yaml.safe_dump(chapter_yml, sort_keys=False), encoding="utf-8"
    )

    api_rows = [
        make_fact_row(
            fact_idx=0,
            fact_code="PROD-API-F-0001",
            path="src/ingest/validator.rs",
            symbol="validate_batch",
            claim="Validates $batch_item properties before ingestion.",
            quote='let event_tag = "$batch_item";',
            slice_text=validator_rs,
            start_line=1,
            end_line=4,
        ),
        make_fact_row(
            fact_idx=1,
            fact_code="PROD-API-F-0002",
            path="src/ingest/limits.rs",
            symbol="MAX_BATCH_BYTES",
            claim="Caps default batch payload size at 5 MB.",
            quote="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            slice_text=limits_rs,
            fact_type="limit",
        ),
        make_fact_row(
            fact_idx=2,
            fact_code="PROD-API-F-0003",
            path="src/queries/session_runner.py",
            symbol="SessionQueryRunner",
            claim="Groups batch items under $session_key.",
            quote="session_key = properties.$session_key",
            slice_text=session_py,
            start_line=1,
            end_line=3,
        ),
    ]
    py_rows = [
        make_fact_row(
            fact_idx=3,
            fact_code="PROD-PY-F-0001",
            path="products/sample_product/backend/legacy_sync.py",
            symbol="list_legacy_syncs",
            surface="PY",
            claim="Lists legacy sync connectors for a team.",
            quote="def list_legacy_syncs(team_id: int) -> list[str]:",
            slice_text=sync_py,
            start_line=1,
            end_line=2,
            fact_type="endpoint",
        )
    ]
    (facts_dir / "facts" / "sample-product" / "api.jsonl").write_text(
        "\n".join(json.dumps(r) for r in api_rows) + "\n", encoding="utf-8"
    )
    (facts_dir / "facts" / "sample-product" / "py.jsonl").write_text(
        "\n".join(json.dumps(r) for r in py_rows) + "\n", encoding="utf-8"
    )

    all_rows = [*api_rows, *py_rows]
    codes_yml = {
        "version": 3,
        "tool": "PROD",
        "surfaces": ["API", "PY", "UI"],
        "live": {"PROD-0": "ch-01-overview", "PROD-0.1": "sec-limits"},
        "titles": {"PROD-0": "Overview", "PROD-0.1": "Events and limits"},
        "slugs": {"PROD-0": "overview"},
        "leaves": {str(r["fact_code"]): str(r["leaf_key"]) for r in all_rows},
        "leafTitles": {str(r["fact_code"]): str(r["claim"]) for r in all_rows},
        "retired": [],
        "retiredLeaves": [
            {
                "code": "PROD-API-F-0010",
                "key": "f3:api:app:src/ingest/old.rs#old_helper:fact:000000000000",
                "title": "Retired historical helper.",
                "op": "retire",
                "to": [],
                "date": "2025-01-15",
                "reason": "Removed before baseline.",
                "surface": "api",
                "kind": "fact",
            }
        ],
    }
    (facts_dir / "data" / "sample-product.codes.yml").write_text(
        yaml.safe_dump(codes_yml, sort_keys=False), encoding="utf-8"
    )

    docsmap = {
        "tool": "sample-product",
        "pins": {"app": "base0001", "docs": "docs0001"},
        "totals": {
            "fresh": 4,
            "prose-backed": 0,
            "stale": 0,
            "contradicted": 0,
            "structural": 2,
            "unverified": 0,
            "unbound": 0,
        },
        "pages": [
            {
                "page": "/docs/sample-product/overview",
                "source": "contents/docs/sample-product/overview.mdx",
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id="sample-product/overview#p0",
                        claim_codes=[],
                        line=1,
                        end_line=3,
                        text="---\ntitle: Sample product\n---",
                        state="structural",
                        kind="frontmatter",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p1",
                        claim_codes=[],
                        line=5,
                        end_line=5,
                        text="## Events and limits",
                        state="structural",
                        kind="heading",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p2",
                        claim_codes=["CLM-001"],
                        line=7,
                        end_line=7,
                        text="The service validates `$batch_item` properties before ingestion.",
                        facts=["PROD-API-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p3",
                        claim_codes=["CLM-002"],
                        line=9,
                        end_line=9,
                        text="Batch requests support payloads up to 5 MB by default.",
                        facts=["PROD-API-F-0002"],
                        cross_facts=["BIL-API-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p4",
                        claim_codes=["CLM-003"],
                        line=11,
                        end_line=11,
                        text="Configure legacy syncs from the Syncs endpoint.",
                        facts=["PROD-PY-F-0001"],
                        cross_facts=["ALT-UI-F-0001"],
                        heading_path="Events and limits",
                    ),
                    make_piece(
                        piece_id="sample-product/overview#p5",
                        claim_codes=["CLM-004"],
                        line=13,
                        end_line=13,
                        text="Groups batch items by `$session_key` during query execution.",
                        facts=["PROD-API-F-0003"],
                        heading_path="Events and limits",
                    ),
                ],
            }
        ],
        "findings": [],
    }
    (facts_dir / "data" / "sample-product.docsmap.json").write_text(
        json.dumps(docsmap, indent=2) + "\n", encoding="utf-8"
    )
    (facts_dir / "data" / "sample-product.reach.json").write_text(
        json.dumps({"tool": "sample-product", "basis": "docsmap", "units": [], "files": []}, indent=2) + "\n",
        encoding="utf-8",
    )

    billing_row = make_fact_row(
        product="billing",
        fact_idx=0,
        fact_code="BIL-API-F-0001",
        path="src/billing/meter.rs",
        symbol="record_batch_units",
        claim="Meters ingested batch units for billing.",
        quote="pub fn record_batch_units()",
        slice_text="pub fn record_batch_units() {}",
    )
    alerts_row = make_fact_row(
        product="alerts",
        fact_idx=0,
        fact_code="ALT-UI-F-0001",
        path="products/alerts/frontend/SyncAlert.tsx",
        symbol="SyncAlert",
        surface="UI",
        claim="Displays alert banner when legacy sync fails.",
        quote="export function SyncAlert()",
        slice_text="export function SyncAlert() {}",
    )
    (facts_dir / "facts" / "billing" / "api.jsonl").write_text(json.dumps(billing_row) + "\n", encoding="utf-8")
    (facts_dir / "facts" / "alerts" / "ui.jsonl").write_text(json.dumps(alerts_row) + "\n", encoding="utf-8")

    env = {
        "FACTS_PRODUCT": "sample-product",
        "FACTS_REPO_DIR": str(facts_repo),
        "DOCS_REPO_DIR": str(docs_dir),
        "SOURCE_REPO_DIR": str(source_dir),
        "FACTS_DOCS_BASE": docs_base,
    }
    return SampleWorkspace(root=tmp_path, facts_dir=facts_dir, docs_dir=docs_dir, source_dir=source_dir, env=env)


def clean_server_from(
    sandbox: SampleWorkspace,
    dest: Path,
    *,
    docs_pages: Sequence[str] = (OVERVIEW_PAGE,),
    source_paths: Sequence[str] = (),
) -> SampleWorkspace:
    """Build a fresh base server workspace and carry over merged docs pages and source changes from `sandbox`."""
    return sync_merged_changes(sandbox, given_workspace(dest), docs_pages=docs_pages, source_paths=source_paths)


def given_linked_workspace(tmp_path: Path) -> SampleWorkspace:
    """Add the facts in `LINKED_FACTS`, each with one claim on its own page, and give `PROD-API-F-0002` a store write port."""
    return extend_linked_workspace(given_workspace(tmp_path))


def given_procedure_workspace(tmp_path: Path) -> SampleWorkspace:
    """Add outline procedures, use cases, and guide pages committed in docs base for procedure-graph tests."""
    return extend_procedure_workspace(given_workspace(tmp_path))
