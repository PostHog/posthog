"""Unit tests for `facts_guard`, `product_scope`, `facts_github` GraphQL loading, and >1 MiB blob uploads."""

from __future__ import annotations

import os
import sys
import json
import base64
import tempfile
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from unittest.mock import MagicMock, patch

import yaml

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.feature_flags import DERIVED_KNOWLEDGE_FLAG
from products.knowledge_writer.backend.logic import docs_pages, facts_guard, facts_limits, pull_requests
from products.knowledge_writer.backend.logic.facts_github import (
    delete_stale_facts_branch,
    list_tree_directories,
    load_remote_product_scopes,
    materialize_product_workspace,
    publish_facts_branch_pull_request,
    read_source_files_at_commit,
)
from products.knowledge_writer.backend.logic.facts_guard import (
    FactsChangeRefused,
    guard_facts_change,
    parse_facts_change,
    read_artifact_bytes_bounded,
    validate_safe_run_id,
)
from products.knowledge_writer.backend.logic.github_prs import (
    COMPANION_PR_START,
    changed_files_for,
    exceptions_sections,
    merge_companion_block,
    skipped_operations_sections,
)
from products.knowledge_writer.backend.logic.product_scope import (
    facts_branch_from_env,
    is_derived_knowledge_enabled,
    load_registered_products,
    match_registered_product,
    match_registered_products,
    parse_public_tools_scopes,
    parse_registered_product,
    parse_repos_map,
)
from products.knowledge_writer.backend.logic.pull_requests import CompanionCheck, decoded_text
from products.knowledge_writer.backend.logic.server_commit import (
    COMMIT_TIMEOUT_SECONDS,
    DIRECTORY_MODE,
    REGULAR_FILE_MODE,
    BaseEntry,
    BaseTree,
    DocsCommit,
    DocsCommitFailed,
    advance_branch_ref,
    build_commit,
    holds_commit_content,
    publish_ref,
    tree_entries,
)
from products.knowledge_writer.backend.logic.writer_change import WriterChange
from products.knowledge_writer.facts_cli.cli import build_parser, resolve_workspace
from products.knowledge_writer.facts_cli.schema import (
    CODE_RE,
    FACTS_TRIAGED_STATE_ENV,
    FactsValidationError,
    SettleSkip,
    StagedException,
)
from products.knowledge_writer.facts_cli.tests.conftest import make_fact_row, make_piece
from products.knowledge_writer.merge_check.sources import LandedChange, read_diff_by_path
from products.tasks.backend.logic.services.docker_sandbox import DockerSandbox
from products.tasks.backend.logic.services.sandbox import ExecutionResult, SandboxBase

BASE_REPOS_YAML = yaml.safe_dump(
    {"app": {"repo": "acme/app", "commit": "b" * 40}, "docs": {"repo": "acme/docs", "commit": "d" * 40}},
    sort_keys=False,
)
BASE_PUBLIC_TOOLS_YAML = yaml.safe_dump(
    {
        "tools": [
            {
                "slug": "sample-product",
                "name": "Sample Product",
                "docs_path": "/docs/sample-product",
                "scopes": [{"slug": "sample-product", "match": "exact"}],
            }
        ]
    },
    sort_keys=False,
)
BASE_CODES_YAML = yaml.safe_dump(
    {
        "version": 3,
        "tool": "PROD",
        "surfaces": ["API", "UI"],
        "live": {"PROD-0": "ch-01"},
        "titles": {"PROD-0": "Overview"},
        "slugs": {"PROD-0": "overview"},
        "leaves": {
            "PROD-API-F-0018": "f3:api:app:src/ingest/validator.rs#validate_batch:fact:111111111111",
            "PROD-API-F-0042": "f3:api:app:src/ingest/limits.rs#MAX_BATCH_BYTES:limit:222222222222",
        },
        "leafTitles": {
            "PROD-API-F-0018": "Validates batch items.",
            "PROD-API-F-0042": "Caps batch payload size at 5 MB.",
        },
        "retired": [],
        "retiredLeaves": [
            {
                "code": "PROD-API-F-0009",
                "key": "f3:api:app:src/ingest/legacy.rs#legacy_sync:endpoint:000000000000",
                "title": "Legacy endpoint.",
                "op": "retire",
                "to": [],
                "date": "2025-11-01",
                "reason": "Removed.",
                "surface": "api",
                "kind": "endpoint",
            }
        ],
    },
    sort_keys=False,
)
BASE_TOOL_YAML = yaml.safe_dump(
    {"tool": {"code": "PROD", "name": "Sample Product"}, "docs_path": "/docs/sample-product", "chapters": []},
    sort_keys=False,
)
BASE_DOCSMAP_JSON = (
    json.dumps(
        {
            "tool": "sample-product",
            "pins": {"app": "b" * 40, "docs": "d" * 40},
            "totals": {"fresh": 1},
            "pages": [
                {
                    "page": "/docs/sample-product/overview",
                    "source": "contents/docs/sample-product/overview.mdx",
                    "live": True,
                    "groups": [],
                    "pieces": [
                        make_piece(
                            piece_id="sample-product/overview#p1",
                            claim_codes=["CLM-002"],
                            line=9,
                            end_line=9,
                            text="Batch requests support payloads up to 5 MB by default.",
                            facts=["PROD-API-F-0042"],
                            cross_facts=["BIL-API-F-0001"],
                        )
                    ],
                }
            ],
            "findings": [],
        },
        indent=2,
    )
    + "\n"
)
BASE_API_JSONL = (
    json.dumps(
        make_fact_row(
            product="sample-product",
            fact_idx=0,
            fact_code="PROD-API-F-0018",
            path="src/ingest/validator.rs",
            symbol="validate_batch",
            claim="Validates batch items.",
            quote='let event_tag = "$batch_item";',
            commit="b" * 40,
            slice_text='let event_tag = "$batch_item";',
        )
    )
    + "\n"
    + json.dumps(
        make_fact_row(
            product="sample-product",
            fact_idx=1,
            fact_code="PROD-API-F-0042",
            path="src/ingest/limits.rs",
            symbol="MAX_BATCH_BYTES",
            claim="Caps batch payload size at 5 MB.",
            quote="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            commit="b" * 40,
            slice_text="pub const MAX_BATCH_BYTES: usize = 5_000_000;",
            fact_type="limit",
        )
    )
    + "\n"
)


def git_unified_patch(base_text: str, head_text: str) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        b_path, h_path = Path(tmp, "base"), Path(tmp, "head")
        b_path.write_text(base_text, encoding="utf-8")
        h_path.write_text(head_text, encoding="utf-8")
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--unified=3", str(b_path), str(h_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        lines = proc.stdout.splitlines(keepends=True)
        hunk_idx = next((idx for idx, line in enumerate(lines) if line.startswith("@@ ")), len(lines))
        return "".join(lines[hunk_idx:])


def base_facts_tree() -> BaseTree:
    texts = {
        "facts/repos.yml": BASE_REPOS_YAML,
        "facts/data/sample-product.codes.yml": BASE_CODES_YAML,
        "facts/outline/sample-product/tool.yml": BASE_TOOL_YAML,
        "facts/data/sample-product.docsmap.json": BASE_DOCSMAP_JSON,
        "facts/facts/sample-product/api.jsonl": BASE_API_JSONL,
    }
    entries: dict[str, BaseEntry | None] = {
        path: BaseEntry(mode=REGULAR_FILE_MODE, oid=f"oid-{idx}") for idx, path in enumerate(texts)
    }
    for directory in (
        "facts",
        "facts/data",
        "facts/outline",
        "facts/outline/sample-product",
        "facts/facts",
        "facts/facts/sample-product",
    ):
        entries[directory] = BaseEntry(mode=DIRECTORY_MODE, oid=f"dir-{directory}")
    return BaseTree(entries=entries, texts=texts)


def make_manifest_bytes(
    *,
    branch_outcome: str = "facts_and_docs",
    files: list[dict],
    staged: dict | None = None,
) -> bytes:
    payload: dict[str, object] = {
        "version": 1,
        "product": "sample-product",
        "base_sha": "f" * 40,
        "source_repository": "acme/app",
        "source_commit_sha": "3" * 40,
        "branch_outcome": branch_outcome,
        "run_id": "run-77",
        "summary": {
            "bumped_pins": 0,
            "updated_facts": ["PROD-API-F-0042"],
            "retired_facts": [],
            "minted_facts": [],
        },
        "verified_quotes": [],
        "files": files,
    }
    if staged is not None:
        payload["staged"] = staged
    return json.dumps(payload).encode("utf-8")


def append_codes_edit(files: list[dict], new_codes_obj: dict) -> None:
    head = yaml.safe_dump(new_codes_obj, sort_keys=False)
    files.append(
        {
            "path": "facts/data/sample-product.codes.yml",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode()).decode("ascii"),
            "patch": git_unified_patch(BASE_CODES_YAML, head),
        }
    )


def append_valid_api_update(files: list[dict], *, extra_rows: list[dict[str, object]] | None = None) -> None:
    unchanged_row = BASE_API_JSONL.splitlines()[0]
    updated_limit_row = make_fact_row(
        product="sample-product",
        fact_idx=1,
        fact_code="PROD-API-F-0042",
        path="src/ingest/limits.rs",
        symbol="MAX_BATCH_BYTES",
        claim="Caps batch payload size at 12 MB.",
        quote="pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        commit="3" * 40,
        slice_text="pub const MAX_BATCH_BYTES: usize = 12_000_000;",
        fact_type="limit",
    )
    rows = [unchanged_row, json.dumps(updated_limit_row), *(json.dumps(row) for row in (extra_rows or []))]
    head = "\n".join(rows) + "\n"
    files.append(
        {
            "path": "facts/facts/sample-product/api.jsonl",
            "status": "modified",
            "content_b64": base64.b64encode(head.encode()).decode("ascii"),
            "patch": git_unified_patch(BASE_API_JSONL, head),
        }
    )


def test_flag_none_fails_closed() -> None:
    fake_team = SimpleNamespace(id=2, uuid="00000000-0000-0000-0000-000000000002", organization_id="org-1")
    with patch("products.knowledge_writer.backend.feature_flags.team_flag_state", return_value=None) as mock_flag:
        assert is_derived_knowledge_enabled(fake_team, facts_repository="acme/register") is False
        mock_flag.assert_called_once_with(DERIVED_KNOWLEDGE_FLAG, fake_team)


def test_product_scope_matches_configured_and_public_tools_prefixes() -> None:
    raw_yaml = yaml.safe_dump(
        {
            "product": "sample-product",
            "prefix": "PROD",
            "docs_roots": ["contents/docs/sample-product"],
            "repo_prefixes": {"acme/app": ["products/sample_product/", "src/ingest/"]},
        }
    )
    prod = parse_registered_product("sample-product", raw_yaml)
    assert match_registered_product("acme/app", ["src/ingest/limits.rs"], [prod]) == prod
    assert match_registered_product("acme/app", ["products/other/api.py"], [prod]) is None

    pub_scopes = parse_public_tools_scopes(BASE_PUBLIC_TOOLS_YAML, ("app", "acme/app"))
    assert "products/sample_product/" in pub_scopes["sample-product"]["app"]

    with patch.dict(os.environ, {"KNOWLEDGE_WRITER_FACTS_BRANCH": "feat/seed-branch"}, clear=False):
        assert facts_branch_from_env() == "feat/seed-branch"


def test_product_scope_handles_malformed_yaml_without_aborting(tmp_path: Path) -> None:
    assert parse_repos_map("app: [unclosed") == {}
    assert parse_public_tools_scopes("tools: [unclosed") == {}
    with pytest.raises(ValueError, match="broken-product"):
        parse_registered_product("broken-product", "tool: [unclosed")

    facts_root = tmp_path / "facts"
    (facts_root / "outline" / "broken").mkdir(parents=True)
    (facts_root / "outline" / "good").mkdir(parents=True)
    (facts_root / "outline" / "broken" / "tool.yml").write_text("tool: [unclosed\n", encoding="utf-8")
    (facts_root / "outline" / "good" / "tool.yml").write_text(BASE_TOOL_YAML, encoding="utf-8")
    loaded = load_registered_products(tmp_path)
    assert [p.slug for p in loaded] == ["good"]


def test_facts_guard_shares_code_regex_and_imports_zero_django() -> None:
    assert facts_guard.CODE_RE is CODE_RE
    raw = make_manifest_bytes(files=[], staged={"proposed": []})
    manifest = parse_facts_change(raw)
    assert manifest.has_staged_mutations is True
    assert not hasattr(manifest, "raw_staged_json")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, products.knowledge_writer.backend.logic.facts_guard; "
            "assert not any(m == 'django' or m.startswith('django.') for m in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
        cwd=Path(__file__).resolve().parents[4],
    )
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    "bad_payload",
    [
        {
            "version": True,
            "product": "sample-product",
            "base_sha": "f" * 40,
            "branch_outcome": "facts_only",
            "files": [],
        },
        {
            "version": "1",
            "product": "sample-product",
            "base_sha": "f" * 40,
            "branch_outcome": "facts_only",
            "files": [],
        },
        {
            "version": 1,
            "product": "sample-product",
            "base_sha": "f" * 40,
            "branch_outcome": "facts_only",
            "summary": {"bumped_pins": []},
            "files": [],
        },
        {
            "version": 1,
            "product": "sample-product",
            "base_sha": "f" * 40,
            "branch_outcome": "facts_only",
            "summary": {"bumped_pins": True},
            "files": [],
        },
    ],
)
def test_parse_facts_change_refuses_non_int_fields(bad_payload: dict[str, object]) -> None:
    with pytest.raises(FactsChangeRefused) as exc_info:
        parse_facts_change(json.dumps(bad_payload).encode("utf-8"))
    assert exc_info.value.reason == "manifest_unreadable"


def test_read_artifact_bytes_bounded_enforces_pre_read_caps() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000101")
    task_id = UUID("00000000-0000-0000-0000-000000000102")

    with (
        patch("posthog.storage.object_storage.head_object") as mock_head,
        patch("products.tasks.backend.facade.api.read_task_run_artifact") as mock_read,
    ):
        with pytest.raises(FactsChangeRefused, match="change_too_large"):
            read_artifact_bytes_bounded(
                run_id,
                task_id,
                2,
                artifact_entry={"size": 100},
                storage_path="s3://huge",
                max_bytes=50,
                too_large_exc=lambda: FactsChangeRefused("change_too_large"),
            )
        mock_head.assert_not_called()
        mock_read.assert_not_called()

        mock_head.return_value = {"ContentLength": 100}
        with pytest.raises(FactsChangeRefused, match="change_too_large"):
            read_artifact_bytes_bounded(
                run_id,
                task_id,
                2,
                artifact_entry=None,
                storage_path="s3://huge",
                max_bytes=50,
                too_large_exc=lambda: FactsChangeRefused("change_too_large"),
            )
        mock_head.assert_called_once_with("s3://huge")
        mock_read.assert_not_called()

        mock_head.return_value = None
        mock_read.return_value = (b"x" * 60, {}, None)
        with pytest.raises(FactsChangeRefused, match="change_too_large"):
            read_artifact_bytes_bounded(
                run_id,
                task_id,
                2,
                artifact_entry=None,
                storage_path="s3://oversize",
                max_bytes=50,
                too_large_exc=lambda: FactsChangeRefused("change_too_large"),
            )


@pytest.mark.parametrize(
    "attack_name, mutator, has_writer_change, expected_refusal",
    [
        (
            "outside_facts_root",
            lambda f: f.append(
                {
                    "path": "scripts/cli.mjs",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"x").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "dotdot_escape",
            lambda f: f.append(
                {
                    "path": "facts/outline/sample-product/../../../package.json",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "other_product_write",
            lambda f: f.append(
                {
                    "path": "facts/data/alerts.codes.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"{}").decode(),
                    "patch": "",
                }
            ),
            True,
            "disallowed_facts_path",
        ),
        (
            "protected_codes_deleted",
            lambda f: f.append({"path": "facts/data/sample-product.codes.yml", "status": "deleted"}),
            True,
            "protected_facts_root_deleted",
        ),
        (
            "duplicate_yaml_key",
            lambda f: f.append(
                {
                    "path": "facts/outline/sample-product/tool.yml",
                    "status": "modified",
                    "content_b64": base64.b64encode(b"docs_path: a\ndocs_path: b\n").decode(),
                    "patch": git_unified_patch(BASE_TOOL_YAML, "docs_path: a\ndocs_path: b\n"),
                }
            ),
            True,
            "invalid_facts_schema",
        ),
        (
            "resurrected_retired_code",
            lambda f: append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0009": "k0", "PROD-API-F-0018": "k1", "PROD-API-F-0042": "k2"},
                    "retired": [],
                    "retiredLeaves": [],
                },
            ),
            True,
            "code_resurrected",
        ),
        (
            "silent_code_drop",
            lambda f: append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0018": "k1"},
                    "retired": [],
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "silent_code_drop",
        ),
        (
            "non_monotonic_mint",
            lambda f: append_codes_edit(
                f,
                {
                    "version": 3,
                    "tool": "PROD",
                    "surfaces": ["API"],
                    "live": {"PROD-0": "ch-01"},
                    "leaves": {"PROD-API-F-0018": "k1", "PROD-API-F-0020": "k3", "PROD-API-F-0042": "k2"},
                    "retired": [],
                    "retiredLeaves": yaml.safe_load(BASE_CODES_YAML)["retiredLeaves"],
                },
            ),
            True,
            "non_monotonic_code_mint",
        ),
    ],
)
def test_facts_guard_refuses_attack_vectors(
    attack_name: str,
    mutator: Callable[[list[dict]], None],
    has_writer_change: bool,
    expected_refusal: str,
) -> None:
    files: list[dict] = []
    mutator(files)
    raw = make_manifest_bytes(files=files)
    with pytest.raises(FactsChangeRefused) as exc_info:
        guard_facts_change(
            parse_facts_change(raw),
            expected_product="sample-product",
            product_prefix="PROD",
            tree=base_facts_tree(),
            seam_codes=frozenset({"BIL-API-F-0001"}),
            has_writer_change=has_writer_change,
        )
    assert exc_info.value.reason == expected_refusal, attack_name


def test_facts_guard_accepts_valid_monotonic_mint() -> None:
    files: list[dict] = []
    minted_row = make_fact_row(
        product="sample-product",
        fact_idx=2,
        fact_code="PROD-API-F-0043",
        path="src/ingest/validator.rs",
        symbol="minted",
        claim="Validates newly minted payload rule.",
        quote="pub fn minted() -> bool { true }",
        commit="3" * 40,
        slice_text="pub fn minted() -> bool { true }",
        fact_type="fact",
    )
    append_valid_api_update(files, extra_rows=[minted_row])
    new_codes = yaml.safe_load(BASE_CODES_YAML)
    new_codes["leafTitles"]["PROD-API-F-0042"] = "Caps batch payload size at 12 MB."
    new_codes["leaves"]["PROD-API-F-0043"] = str(minted_row["leaf_key"])
    new_codes["leafTitles"]["PROD-API-F-0043"] = str(minted_row["claim"])
    append_codes_edit(files, new_codes)

    manifest = parse_facts_change(make_manifest_bytes(branch_outcome="facts_only", files=files))
    changed = guard_facts_change(
        manifest,
        expected_product="sample-product",
        product_prefix="PROD",
        tree=base_facts_tree(),
        seam_codes=frozenset({"BIL-API-F-0001"}),
        has_writer_change=False,
    )
    assert len(changed) == 2


def test_tree_entries_uploads_blobs_over_1_mib_before_tree_creation() -> None:
    assert is_derived_knowledge_enabled(None, facts_repository="acme/register") is False
    change = WriterChange(
        written={
            "facts/data/sample-product.docsmap.json": b"x" * 1_100_000,
            "facts/outline/sample-product/tool.yml": b"prefix: PROD\n",
        },
        deleted=frozenset(),
        patches={},
    )
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.return_value = MagicMock(status_code=201, json=MagicMock(return_value={"sha": "blob123"}))

    entries = {e["path"]: e for e in tree_entries(change, github, "acme/register")}
    github.api_request.assert_called_once()
    assert github.api_request.call_args.args[:2] == ("POST", "/repos/acme/register/git/blobs")
    assert entries["facts/data/sample-product.docsmap.json"]["sha"] == "blob123"
    assert "content" not in entries["facts/data/sample-product.docsmap.json"]
    assert entries["facts/outline/sample-product/tool.yml"]["content"] == "prefix: PROD\n"


def test_server_commit_timeouts_and_empty_change_commit() -> None:
    github = MagicMock(spec=GitHubIntegration)
    github.api_request.side_effect = [
        MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "base-tree-sha"}})),
        MagicMock(status_code=201, json=MagicMock(return_value={"sha": "new-commit-sha"})),
        MagicMock(status_code=422, text="exists"),
        MagicMock(status_code=200, json=MagicMock(return_value={"object": {"sha": "branch-head"}})),
        MagicMock(
            status_code=200,
            json=MagicMock(return_value={"tree": {"sha": "base-tree-sha"}, "parents": [{"sha": "base-sha"}]}),
        ),
        MagicMock(status_code=200),
    ]
    commit = build_commit(
        github,
        "acme/register",
        WriterChange(written={}, deleted=frozenset(), patches={}),
        "base-sha",
        message="dispute-only",
    )
    assert commit == DocsCommit(sha="new-commit-sha", tree_sha="base-tree-sha", base_sha="base-sha")
    assert publish_ref(github, "acme/register", "knowledge-writer/facts-1", commit) is True
    assert advance_branch_ref(github, "acme/register", "main", commit) is True
    assert all(call.kwargs.get("timeout") == COMMIT_TIMEOUT_SECONDS for call in github.api_request.call_args_list)
    assert all("/git/trees" not in call.args[1] for call in github.api_request.call_args_list)

    check_gh = MagicMock(spec=GitHubIntegration)
    check_gh.api_request.return_value = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"tree": {"sha": "base-tree-sha"}, "parents": [{"sha": "base-sha"}]}),
    )
    assert holds_commit_content(check_gh, "acme/register", "head", commit) is True
    assert check_gh.api_request.call_args.kwargs.get("timeout") == COMMIT_TIMEOUT_SECONDS


def test_facts_github_loads_remote_scopes_and_materializes_only_product_files() -> None:
    gh = MagicMock(spec=GitHubIntegration)
    requested_paths: list[frozenset[str]] = []

    def fake_base_tree(
        _gh: GitHubIntegration,
        _repo: str,
        _sha: str,
        paths: frozenset[str],
        *,
        max_text_bytes: int | None = None,
    ) -> BaseTree:
        assert max_text_bytes is not None
        requested_paths.append(paths)
        all_texts = {
            "facts/repos.yml": BASE_REPOS_YAML,
            "facts/public-tools.yml": BASE_PUBLIC_TOOLS_YAML,
            "facts/outline/sample-product/tool.yml": BASE_TOOL_YAML,
            "facts/data/sample-product.docsmap.json": BASE_DOCSMAP_JSON,
            "facts/facts/sample-product/api.jsonl": BASE_API_JSONL,
            "src/ingest/validator.rs": "pub fn validate_batch() {}\n",
            "src/ingest/limits.rs": "pub const MAX_BATCH_BYTES: usize = 5_000_000;\n",
        }
        return BaseTree(
            entries={p: BaseEntry(mode=REGULAR_FILE_MODE, oid="oid") for p in paths if p in all_texts},
            texts={p: all_texts.get(p) for p in paths},
        )

    def fake_list_dirs(
        _gh: GitHubIntegration, _repo: str, _sha: str, dirs: tuple[str, ...]
    ) -> dict[str, list[tuple[str, int]]]:
        mapping = {
            "facts/outline": [("sample-product", DIRECTORY_MODE), ("other-product", DIRECTORY_MODE)],
            "facts/outline/sample-product": [("tool.yml", REGULAR_FILE_MODE)],
            "facts/facts/sample-product": [("api.jsonl", REGULAR_FILE_MODE)],
        }
        return {d: mapping.get(d, []) for d in dirs}

    with (
        patch("products.knowledge_writer.backend.logic.facts_github.docs_branch_head", return_value="a" * 40),
        patch("products.knowledge_writer.backend.logic.facts_github.base_tree", side_effect=fake_base_tree),
        patch("products.knowledge_writer.backend.logic.facts_github.list_tree_directories", side_effect=fake_list_dirs),
    ):
        sha, repo_key, products = load_remote_product_scopes(
            gh,
            "acme/register",
            "feat/seed",
            source_repository="acme/app",
        )
        assert sha == "a" * 40
        assert repo_key == "app"
        assert [p.slug for p in products] == ["sample-product"]
        assert all(not any(p.endswith(".jsonl") or p.endswith(".reach.json") for p in req) for req in requested_paths)

        requested_paths.clear()
        with materialize_product_workspace(gh, "acme/register", sha, "sample-product", include_codes=False) as (
            repo_dir,
            before_files,
        ):
            assert "facts/facts/sample-product/api.jsonl" in before_files
            assert "facts/data/sample-product.codes.yml" not in before_files
            assert (repo_dir / "facts/data/sample-product.docsmap.json").is_file()

        requested_paths.clear()
        batched = read_source_files_at_commit(
            gh,
            "acme/app",
            "3" * 40,
            ("src/ingest/validator.rs", "src/ingest/limits.rs", "../escape.rs"),
        )
        assert len(requested_paths) == 1
        assert sorted(batched) == ["src/ingest/limits.rs", "src/ingest/validator.rs"]


def test_facts_github_cross_product_links_batching_and_workspace_cap() -> None:
    gh = MagicMock(spec=GitHubIntegration)
    calls: list[dict[str, str]] = []

    def fake_tree_objects(_gh: GitHubIntegration, _query: str, variables: dict[str, str]) -> dict[str, object]:
        calls.append(variables)
        return {k: {"entries": [{"name": "a.yml", "mode": REGULAR_FILE_MODE}]} for k in variables if k.startswith("d")}

    with patch("products.knowledge_writer.backend.logic.facts_github.base_tree_objects", side_effect=fake_tree_objects):
        dirs = [f"facts/outline/prod-{i}" for i in range(105)]
        listed = list_tree_directories(gh, "acme/register", "a" * 40, dirs)
    assert len(calls) == 2
    assert len(listed) == 105

    cross_texts = {
        "facts/repos.yml": BASE_REPOS_YAML,
        "facts/outline/sample-product/tool.yml": BASE_TOOL_YAML,
        "facts/facts/sample-product/api.jsonl": BASE_API_JSONL,
        "facts/data/sample-product.docsmap.json": BASE_DOCSMAP_JSON,
        "facts/facts/billing/api.jsonl": BASE_API_JSONL,
        "facts/data/billing.docsmap.json": BASE_DOCSMAP_JSON,
        "facts/data/billing.links.jsonl": '{"kind":"ref","dependent":"BIL-API-F-0001","depends_on":"PROD-API-F-0042","key":"MAX_BATCH_BYTES"}\n',
    }
    dir_map = {
        "facts/outline": [("sample-product", DIRECTORY_MODE), ("billing", DIRECTORY_MODE)],
        "facts/facts": [("sample-product", DIRECTORY_MODE), ("billing", DIRECTORY_MODE)],
        "facts/data": [("billing.links.jsonl", REGULAR_FILE_MODE), ("billing.codes.yml", REGULAR_FILE_MODE)],
        "facts/outline/sample-product": [("tool.yml", REGULAR_FILE_MODE)],
        "facts/facts/sample-product": [("api.jsonl", REGULAR_FILE_MODE)],
        "facts/facts/billing": [("api.jsonl", REGULAR_FILE_MODE)],
    }

    with (
        patch(
            "products.knowledge_writer.backend.logic.facts_github.list_tree_directories",
            side_effect=lambda _g, _r, _s, ds: {d: dir_map.get(d, []) for d in ds},
        ),
        patch(
            "products.knowledge_writer.backend.logic.facts_github.base_tree",
            side_effect=lambda _g, _r, _s, ps, **_kw: BaseTree(
                entries={p: BaseEntry(mode=REGULAR_FILE_MODE, oid="oid") for p in ps if p in cross_texts},
                texts={p: cross_texts.get(p) for p in ps},
            ),
        ),
    ):
        with materialize_product_workspace(
            gh, "acme/register", "a" * 40, "sample-product", include_codes=False, include_cross_product=True
        ) as (repo_dir, before_files):
            assert "facts/data/billing.links.jsonl" in before_files
            assert "facts/data/billing.docsmap.json" in before_files
            assert "facts/data/billing.codes.yml" not in before_files
            assert (repo_dir / "facts/data/billing.links.jsonl").is_file()

        with (
            patch.object(facts_limits, "MAX_MATERIALIZED_WORKSPACE_BYTES", 100),
            pytest.raises(DocsCommitFailed, match="MAX_MATERIALIZED_WORKSPACE_BYTES"),
        ):
            with materialize_product_workspace(
                gh, "acme/register", "a" * 40, "sample-product", include_codes=False, include_cross_product=True
            ):
                pass

    gh.api_request.return_value = MagicMock(status_code=404)
    delete_stale_facts_branch(gh, "acme/register", "knowledge-writer/facts-stale-1")
    assert gh.api_request.call_args.kwargs.get("timeout") == COMMIT_TIMEOUT_SECONDS


@pytest.mark.parametrize(("ref_read_status", "is_withdrawn"), [(404, True), (200, False)])
def test_delete_stale_facts_branch_counts_a_422_as_deleted_only_when_the_ref_is_gone(
    ref_read_status: int, is_withdrawn: bool
) -> None:
    gh = MagicMock(spec=GitHubIntegration)
    gh.api_request.side_effect = [MagicMock(status_code=422), MagicMock(status_code=ref_read_status)]

    assert delete_stale_facts_branch(gh, "acme/register", "knowledge-writer/facts-stale-1") is is_withdrawn


def test_changed_files_for_refuses_a_docs_page_whose_base_text_is_over_the_blob_bound() -> None:
    change = WriterChange(written={"contents/docs/page.md": b"new page\n"}, deleted=frozenset(), patches={})
    tree = BaseTree(
        entries={
            "contents": BaseEntry(mode=DIRECTORY_MODE, oid="d1"),
            "contents/docs": BaseEntry(mode=DIRECTORY_MODE, oid="d2"),
            "contents/docs/page.md": BaseEntry(mode=REGULAR_FILE_MODE, oid="oversized"),
        },
        texts={"contents/docs/page.md": None},
    )

    assert changed_files_for(change, tree) is None


def test_read_diff_by_path_respects_max_diff_bytes_and_cli_at_spill(tmp_path: Path) -> None:
    big_diff = (
        "diff --git a/src/a.py b/src/a.py\n+line1\n+line2\ndiff --git a/src/b.py b/src/b.py\n+" + ("x" * 200) + "\n"
    )
    gh = MagicMock()
    gh.api_request.return_value = MagicMock(text=big_diff, raise_for_status=MagicMock())
    truncated = read_diff_by_path(
        gh, LandedChange(repository="acme/app", after="a" * 40, pull_request_number=1), max_diff_bytes=60
    )
    assert "src/a.py" in truncated
    assert "src/b.py" not in truncated
    assert sum(len(v.encode("utf-8")) for v in truncated.values()) <= 60

    spill = tmp_path / "triaged.json"
    spill.write_text('{"stale_facts":["PROD-API-F-0001"]}', encoding="utf-8")
    parser = build_parser()
    args = parser.parse_args(["query", "batch"])
    ws = resolve_workspace(args, env={FACTS_TRIAGED_STATE_ENV: f"@{spill}"})
    assert ws.triaged_state_json == '{"stale_facts":["PROD-API-F-0001"]}'
    with pytest.raises(FactsValidationError, match="FACTS_TRIAGED_STATE"):
        resolve_workspace(args, env={FACTS_TRIAGED_STATE_ENV: f"@{tmp_path / 'missing.json'}"})


def test_merge_companion_block_and_exception_skip_formatters() -> None:
    initial = "Derived-knowledge update.\n\n<!-- knowledge-writer-sources -->\n- https://x\n<!-- /knowledge-writer-sources -->"
    once = merge_companion_block(initial, "Companion docs PR", "https://github.com/acme/docs/pull/10")
    twice = merge_companion_block(once, "Companion docs PR", "https://github.com/acme/docs/pull/10")
    assert once == twice
    assert twice.count(COMPANION_PR_START) == 1

    exc_secs = exceptions_sections([StagedException(rule="no-fact", target="CLM-009", why="Conceptual overview.")])
    assert "`should:no-fact` on `CLM-009`: Conceptual overview." in "\n".join(exc_secs)
    skip_secs = skipped_operations_sections([SettleSkip(rule="must:not-invalidated", target="PROD-API-F-0002")])
    assert "`must:not-invalidated` on `PROD-API-F-0002`" in "\n".join(skip_secs)


@pytest.mark.parametrize("bad_run_id", ["/etc/target", "../../x", "", "run/nested", "run_underscore"])
def test_facts_guard_refuses_unsafe_run_id_and_unsupported_version(bad_run_id: str) -> None:
    with pytest.raises(FactsChangeRefused, match="invalid_run_id"):
        validate_safe_run_id(bad_run_id)
    bad_run_payload = json.loads(make_manifest_bytes(branch_outcome="facts_only", files=[]))
    bad_run_payload["run_id"] = bad_run_id
    with pytest.raises(FactsChangeRefused, match="invalid_run_id"):
        parse_facts_change(json.dumps(bad_run_payload).encode("utf-8"))

    bad_ver_payload = json.loads(make_manifest_bytes(branch_outcome="facts_only", files=[]))
    bad_ver_payload["version"] = 99
    with pytest.raises(FactsChangeRefused, match="unsupported_manifest_version"):
        parse_facts_change(json.dumps(bad_ver_payload).encode("utf-8"))


def test_product_scope_merges_reach_json_with_public_tools_and_matches_multiple_products(tmp_path: Path) -> None:
    facts_root = tmp_path / "facts"
    (facts_root / "outline" / "surveys").mkdir(parents=True)
    (facts_root / "outline" / "analytics").mkdir(parents=True)
    (facts_root / "data").mkdir(parents=True)
    (facts_root / "repos.yml").write_text(BASE_REPOS_YAML, encoding="utf-8")
    (facts_root / "public-tools.yml").write_text(
        yaml.safe_dump(
            {
                "tools": [
                    {"slug": "surveys", "scopes": [{"slug": "surveys", "match": "exact"}]},
                    {"slug": "analytics", "scopes": [{"slug": "analytics", "match": "exact"}]},
                ]
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (facts_root / "outline" / "surveys" / "tool.yml").write_text(
        yaml.safe_dump({"tool": {"code": "SURV", "name": "Surveys"}, "docs_path": "/docs/surveys"}, sort_keys=False),
        encoding="utf-8",
    )
    (facts_root / "outline" / "analytics" / "tool.yml").write_text(
        yaml.safe_dump(
            {
                "tool": {"code": "ANL", "name": "Analytics"},
                "docs_path": "/docs/analytics",
                "repo_prefixes": {"app": ["products/analytics/"]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (facts_root / "data" / "surveys.reach.json").write_text(
        json.dumps({"files": [{"repo": "app", "path": "frontend/src/scenes/surveys/SurveyEditor.tsx"}]}),
        encoding="utf-8",
    )
    (facts_root / "data" / "analytics.reach.json").write_text(
        json.dumps({"files": [{"repo": "app", "path": "rust/hogql/query.rs"}]}),
        encoding="utf-8",
    )

    products = load_registered_products(tmp_path)
    by_slug = {p.slug: p for p in products}
    assert "products/surveys/" in by_slug["surveys"].repo_prefixes["app"]
    assert "frontend/src/" in by_slug["surveys"].repo_prefixes["app"]
    assert "products/analytics/" in by_slug["analytics"].repo_prefixes["app"]
    assert "rust/hogql/" in by_slug["analytics"].repo_prefixes["app"]

    matched_all = match_registered_products(
        "acme/app",
        ["frontend/src/scenes/surveys/SurveyEditor.tsx", "rust/hogql/query.rs"],
        products,
    )
    assert [p.slug for p in matched_all] == ["analytics", "surveys"]
    assert (
        match_registered_product(
            "acme/app",
            ["frontend/src/scenes/surveys/SurveyEditor.tsx", "rust/hogql/query.rs"],
            products,
        )
        == matched_all[0]
    )


def test_publish_settle_branch_recovers_from_diverged_ref_on_retry() -> None:
    gh = MagicMock(spec=GitHubIntegration)
    gh.api_request.side_effect = [
        MagicMock(status_code=200, json=MagicMock(return_value={"tree": {"sha": "base-tree"}})),
        MagicMock(status_code=201, json=MagicMock(return_value={"sha": "new-tree"})),
        MagicMock(status_code=201, json=MagicMock(return_value={"sha": "new-commit"})),
        MagicMock(status_code=422, text="Reference already exists"),
        MagicMock(status_code=200, json=MagicMock(return_value={"object": {"sha": "old-branch-head"}})),
        MagicMock(
            status_code=200,
            json=MagicMock(return_value={"tree": {"sha": "old-tree"}, "parents": [{"sha": "stale-base"}]}),
        ),
        MagicMock(status_code=200),
    ]
    gh.create_pull_request.return_value = {"success": False, "status_code": 422}
    gh.get_open_pull_request_for_head.return_value = {
        "number": 77,
        "url": "https://github.com/acme/register/pull/77",
    }

    pr = publish_facts_branch_pull_request(
        gh,
        "acme/register",
        "main",
        "moved-main-sha",
        "knowledge-writer/facts-settle-sample-product-pr99",
        WriterChange(written={"facts/data/sample-product.codes.yml": b"version: 3\n"}, deleted=frozenset(), patches={}),
        "settle commit",
        "settle pr",
        "settle body",
    )
    assert pr.number == 77
    patch_calls = [c for c in gh.api_request.call_args_list if c.args[0] == "PATCH"]
    assert len(patch_calls) == 1
    assert patch_calls[0].kwargs["json_body"] == {"sha": "new-commit", "force": True}


def test_docker_sandbox_clone_repository_accepts_commit_sha() -> None:
    sandbox = DockerSandbox.__new__(DockerSandbox)
    expected = ExecutionResult(stdout="ok", stderr="", exit_code=0, error=None)
    with (
        patch(
            "products.tasks.backend.logic.services.docker_sandbox.parse_sandbox_repo_mount_map",
            return_value={},
        ),
        patch.object(SandboxBase, "clone_repository", return_value=expected) as mock_super,
    ):
        res = sandbox.clone_repository("acme/app", github_token="tok", commit_sha="a" * 40)
    assert res == expected
    assert mock_super.call_args.kwargs["commit_sha"] == "a" * 40


def test_pull_requests_reexports_companion_check_and_decoded_text() -> None:
    assert CompanionCheck is docs_pages.CompanionCheck
    assert decoded_text is docs_pages.decoded_text
    assert "CompanionCheck" in pull_requests.__all__
    assert "decoded_text" in pull_requests.__all__
