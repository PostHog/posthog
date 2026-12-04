"""Unit tests for `facts_guard`, `product_scope`, `facts_github` GraphQL loading, and >1 MiB blob uploads."""

from __future__ import annotations

import os
import json
import base64
import tempfile
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from unittest.mock import MagicMock, patch

import yaml

from posthog.models.integration import GitHubIntegration

from products.knowledge_writer.backend.feature_flags import DERIVED_KNOWLEDGE_FLAG
from products.knowledge_writer.backend.logic import facts_guard
from products.knowledge_writer.backend.logic.facts_github import (
    load_remote_product_scopes,
    materialize_product_workspace,
    read_source_files_at_commit,
)
from products.knowledge_writer.backend.logic.facts_guard import (
    FactsChangeRefused,
    guard_facts_change,
    parse_facts_change,
)
from products.knowledge_writer.backend.logic.github_prs import COMPANION_PR_START, merge_companion_block
from products.knowledge_writer.backend.logic.product_scope import (
    facts_branch_from_env,
    is_derived_knowledge_enabled,
    match_registered_product,
    parse_public_tools_scopes,
    parse_registered_product,
)
from products.knowledge_writer.backend.logic.server_commit import (
    DIRECTORY_MODE,
    REGULAR_FILE_MODE,
    BaseEntry,
    BaseTree,
    tree_entries,
)
from products.knowledge_writer.backend.logic.writer_change import WriterChange
from products.knowledge_writer.facts_cli.schema import CODE_RE
from products.knowledge_writer.facts_cli.tests.conftest import make_fact_row, make_piece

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


def test_facts_guard_shares_code_regex_and_imports_zero_django() -> None:
    assert facts_guard.CODE_RE is CODE_RE
    raw = make_manifest_bytes(files=[], staged={"proposed": []})
    manifest = parse_facts_change(raw)
    assert manifest.has_staged_mutations is True
    assert not hasattr(manifest, "raw_staged_json")
    proc = subprocess.run(
        [
            ".venv/bin/python",
            "-c",
            "import sys, products.knowledge_writer.backend.logic.facts_guard; "
            "assert not any(m == 'django' or m.startswith('django.') for m in sys.modules)",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr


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
        del max_text_bytes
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
        patch(
            "products.knowledge_writer.backend.logic.facts_github.docs_branch_head", return_value="a" * 40, create=True
        ),
        patch(
            "products.knowledge_writer.backend.logic.facts_github.base_tree", side_effect=fake_base_tree, create=True
        ),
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


def test_merge_companion_block_is_idempotent_on_retry() -> None:
    initial = "Derived-knowledge update.\n\n<!-- knowledge-writer-sources -->\n- https://x\n<!-- /knowledge-writer-sources -->"
    once = merge_companion_block(initial, "Companion docs PR", "https://github.com/acme/docs/pull/10")
    twice = merge_companion_block(once, "Companion docs PR", "https://github.com/acme/docs/pull/10")
    assert once == twice
    assert twice.count(COMPANION_PR_START) == 1
