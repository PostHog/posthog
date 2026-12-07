"""Zero-trust local server verification, settlement, prompt building, and ACP tool-trace parsing."""

from __future__ import annotations

import hashlib
import dataclasses
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from posthog.dataclasses import frozen

from products.knowledge_writer.backend.facade.contracts import DocsRequest, TriagedFactsState
from products.knowledge_writer.backend.facade.enums import DocsRequestSource
from products.knowledge_writer.backend.logic import (
    docs_pages,
    facts_guard,
    facts_launch,
    github_prs,
    launch,
    server_commit,
    writer_change,
)
from products.knowledge_writer.backend.logic.routing import PageRouting
from products.knowledge_writer.facts_cli.schema import (
    CallerRole,
    FactsError,
    FactsWorkspace,
    SettleInput,
    SettleOutcome,
    SettleOutput,
    VerifyInput,
)
from products.knowledge_writer.facts_cli.settle_cmd import cmd_settle, cmd_verify
from products.knowledge_writer.facts_cli.staged import StagedFactsChange, load_staged_change
from products.tasks.backend.facade.contracts import TaskRunInputFile

from .fixtures import DOCS_REPO_KEY, DOCS_ROOTS, PRODUCT_PREFIX, PRODUCT_SLUG, SOURCE_REPO_KEY
from .workspace import MaterializedCaseWorkspace, snapshot_register_state


@frozen
class PreparedCaseLaunch:
    request: DocsRequest
    routing: PageRouting
    derived: facts_launch.DerivedLaunchArtifacts
    description: str
    first_message: str


@frozen
class ServerEvalOutcome:
    verify_ok: bool
    verify_error: str | None = None
    publication_check_ok: bool = True
    publication_refusal: str | None = None
    branch_outcome: str | None = None
    settle_merged_ok: bool = False
    settle_closed_ok: bool = False
    settle_error: str | None = None
    settle_skipped_count: int = 0
    bindings_count: int = 0
    removed_claims_count: int = 0
    docs_files_changed: tuple[str, ...] = ()
    granted_exceptions: tuple[tuple[str, str], ...] = ()
    proposed_codes: tuple[str, ...] = ()
    updated_codes: tuple[str, ...] = ()
    retired_codes: tuple[str, ...] = ()
    settled_facts: Mapping[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    settled_claims: Mapping[str, dict[str, Any]] = dataclasses.field(default_factory=dict)
    fact_diffs: tuple[dict[str, Any], ...] = ()
    claim_diffs: tuple[dict[str, Any], ...] = ()

    def to_artifact_update(self) -> dict[str, Any]:
        raw = dataclasses.asdict(self)
        for key in (
            "docs_files_changed",
            "proposed_codes",
            "updated_codes",
            "retired_codes",
            "fact_diffs",
            "claim_diffs",
        ):
            raw[key] = list(raw[key])
        raw["granted_exceptions"] = [list(pair) for pair in self.granted_exceptions]
        return raw


def _format_triaged_codes_lines(triaged: TriagedFactsState) -> str:
    fields = (
        "recheck_facts",
        "stale_facts",
        "gone_facts",
        "stale_claims",
        "contradicted_claims",
        "unmapped_files",
        "unmapped_symbols",
    )
    lines = [f"- {name}: {', '.join(vals)}" for name in fields if (vals := getattr(triaged, name))]
    return "\n".join(lines) if lines else "- none"


def _build_facts_only_prompt(ws: MaterializedCaseWorkspace) -> str:
    triage_block = _format_triaged_codes_lines(ws.stage1_decision.triaged_facts)
    return (
        f"Reconcile only the derived-knowledge facts register for product `{PRODUCT_SLUG}` (`FACTS_REPO_DIR`) "
        f"against the real repository code in `SOURCE_REPO_DIR`.\n\n"
        f"Use `{facts_launch.FACTS_SANDBOX_SCRIPT_PATH}` (`FACTS_STAGE=writer`, `FACTS_PRODUCT`, `FACTS_RUN_ID`, "
        "`FACTS_DOCS_BASE`, `FACTS_DIFF`, and `FACTS_TRIAGED_STATE` are pre-set). "
        "Do not run `check`, `judge`, or `groom`.\n\n"
        f"Stage 1 triage items:\n{triage_block}\n\n"
        "Inspect affected facts and claims with `facts query` and `facts impact`, read the real symbols "
        "in `SOURCE_REPO_DIR`, and update the register (`facts edit`, `facts propose`, or `facts retire`) "
        "only where code justifies it. Keep summaries unchanged when runtime behavior did not change.\n\n"
        "Do NOT edit any files in `DOCS_REPO_DIR` and do NOT run `facts bind` or upload `writer-change.json`. "
        "When done, run `facts export --out .git/facts-change.json` from `DOCS_REPO_DIR` and call "
        "`upload_artifact` with `.git/facts-change.json` under the name `facts-change.json`."
    )


def build_case_launch(ws: MaterializedCaseWorkspace) -> PreparedCaseLaunch:
    scenario = ws.scenario
    dedupe_id = f"knowledge_writer:repo_merge:{scenario.name}-{ws.run_tag}"
    request = DocsRequest(
        source=DocsRequestSource.REPO_MERGE,
        source_url=f"https://github.com/{ws.source_repo_slug}/commit/{ws.source_head_sha[:12]}",
        evidence=scenario.evidence,
        change_kind=scenario.change_kind,
        suggested_page_urls=scenario.routed_page_urls,
        trigger_instructions="",
        dedupe_id=dedupe_id,
        source_repository=ws.source_repo_slug,
        source_commit_sha=ws.source_head_sha,
        product_slug=PRODUCT_SLUG,
        facts_base_sha=ws.facts_base_sha,
        triaged_facts=ws.stage1_decision.triaged_facts,
    )
    routing = PageRouting(page_urls=scenario.routed_page_urls)
    derived = facts_launch.build_derived_launch_artifacts(
        facts_launch.DerivedLaunchConfig(
            product_slug=PRODUCT_SLUG,
            facts_repository=ws.register_repo_slug,
            facts_base_sha=ws.facts_base_sha,
            docs_repository=ws.docs_repo_slug,
            docs_base_sha=ws.docs_base_sha,
            source_repository=ws.source_repo_slug,
            source_commit_sha=ws.source_head_sha,
            dedupe_id=dedupe_id,
            run_id=ws.run_id,
            triaged_facts=ws.stage1_decision.triaged_facts,
        )
    )
    if scenario.mode == "facts_and_docs":
        return docs_writer_launch(request, routing, derived, docs_base_sha=ws.docs_base_sha)
    description = _build_facts_only_prompt(ws)
    return PreparedCaseLaunch(
        request=request, routing=routing, derived=derived, description=description, first_message=description
    )


def docs_writer_launch(
    request: DocsRequest,
    routing: PageRouting,
    derived: facts_launch.DerivedLaunchArtifacts,
    *,
    docs_base_sha: str,
) -> PreparedCaseLaunch:
    writer_prompt = launch.build_writer_prompt(request, routing, base_sha=docs_base_sha)
    description = f"{writer_prompt}\n\n{derived.prompt_section}" if derived.prompt_section else writer_prompt
    dummy_diff = TaskRunInputFile(
        id="source-diff",
        name=docs_pages.SOURCE_DIFF_ATTACHMENT_NAME,
        storage_path="eval/source-diff",
        size_bytes=1,
        content_type="text/plain",
    )
    return PreparedCaseLaunch(
        request=request,
        routing=routing,
        derived=derived,
        description=description,
        first_message=launch.first_writer_message(description, [dummy_diff]),
    )


def _build_local_base_tree(repo_dir: Path, paths: frozenset[str]) -> server_commit.BaseTree:
    entries: dict[str, server_commit.BaseEntry | None] = {}
    texts: dict[str, str | None] = {}
    for rel in sorted(set(paths) | {anc for p in paths for anc in docs_pages.ancestor_directories(p) if anc}):
        full = repo_dir / rel
        if full.is_dir():
            entries[rel] = server_commit.BaseEntry(mode=server_commit.DIRECTORY_MODE, oid="0" * 40)
        elif full.is_file():
            raw = full.read_bytes()
            entries[rel] = server_commit.BaseEntry(
                mode=server_commit.REGULAR_FILE_MODE, oid=hashlib.sha256(raw).hexdigest()[:40]
            )
            texts[rel] = docs_pages.decoded_text(raw)
        else:
            entries[rel], texts[rel] = None, None
    return server_commit.BaseTree(entries=entries, texts=texts)


def _apply_and_check_writer_change(
    docs_dir: Path, docs_repo_slug: str, change: writer_change.WriterChange | None
) -> tuple[bool, str | None, tuple[str, ...]]:
    if change is None:
        return True, None, ()
    docs_tree = _build_local_base_tree(docs_dir, change.paths)
    changed_docs = github_prs.changed_files_for(change, docs_tree)
    if changed_docs is None:
        return False, "unsafe_base_entry", ()
    pub = github_prs.publication_check(
        changed_docs, DOCS_ROOTS, docs_repo_slug, docs_tree.texts, github_prs.head_texts(change)
    )
    if pub.refusal is not None:
        return False, pub.refusal, tuple(sorted(change.paths))
    for rel, raw in sorted(change.written.items()):
        dest = docs_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
    for rel in sorted(change.deleted):
        (docs_dir / rel).unlink(missing_ok=True)
    return True, None, tuple(sorted(change.paths))


def _compute_piece_diffs(
    before: Mapping[str, dict[str, Any]], after: Mapping[str, dict[str, Any]], key_field: str
) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            key_field: code,
            "status": "added" if before.get(code) is None else ("removed" if after.get(code) is None else "updated"),
            "before": before.get(code),
            "after": after.get(code),
        }
        for code in sorted(set(before) | set(after))
        if before.get(code) != after.get(code)
    )


def _server_workspace(snapshot_dir: Path, ws: MaterializedCaseWorkspace) -> FactsWorkspace:
    return FactsWorkspace(
        facts_dir=snapshot_dir / "register" / "facts",
        docs_dir=snapshot_dir / "posthog.com",
        source_dirs={SOURCE_REPO_KEY: snapshot_dir / "posthog", DOCS_REPO_KEY: snapshot_dir / "posthog.com"},
        role=CallerRole.SERVER,
        run_id=ws.run_id,
        triaged_state_json=ws.triaged_json,
    )


def _guard_and_load_staged(
    ws: MaterializedCaseWorkspace, raw_facts: bytes, has_writer_change: bool
) -> tuple[StagedFactsChange, Path, str]:
    manifest = facts_guard.parse_facts_change(raw_facts)
    lookup = set(manifest.paths) | {
        f"facts/data/{PRODUCT_SLUG}.codes.yml",
        f"facts/data/{PRODUCT_SLUG}.docsmap.json",
        f"facts/outline/{PRODUCT_SLUG}/tool.yml",
        f"facts/outline/{PRODUCT_SLUG}/ch-execution-performance.yml",
    }
    facts_guard.guard_facts_change(
        manifest,
        expected_product=PRODUCT_SLUG,
        product_prefix=PRODUCT_PREFIX,
        tree=_build_local_base_tree(ws.server_merged_dir / "register", frozenset(lookup)),
        has_writer_change=has_writer_change,
    )
    staged_path = ws.root / "server-facts-change.json"
    staged_path.write_bytes(raw_facts)
    return load_staged_change(staged_path), staged_path, manifest.branch_outcome


def _settle_outcome(
    server_ws: FactsWorkspace, ws: MaterializedCaseWorkspace, staged_path: Path, pr_number: int, outcome: SettleOutcome
) -> SettleOutput:
    return cmd_settle(
        server_ws,
        SettleInput(
            product=PRODUCT_SLUG,
            run_id=ws.run_id,
            pr_number=pr_number,
            outcome=outcome,
            staged_path=staged_path,
            diff_path=ws.diff_path,
        ),
    )


def evaluate_exported_artifacts(
    ws: MaterializedCaseWorkspace, *, raw_facts: bytes | None, raw_writer: bytes | None, pr_number: int = 101
) -> ServerEvalOutcome:
    if raw_facts is None:
        return ServerEvalOutcome(verify_ok=False, verify_error="missing facts-change.json")
    try:
        wc = writer_change.parse_writer_change(raw_writer) if raw_writer is not None else None
        staged, staged_path, branch_outcome = _guard_and_load_staged(ws, raw_facts, wc is not None)
    except (facts_guard.FactsChangeRefused, writer_change.WriterChangeRefused, FactsError) as err:
        return ServerEvalOutcome(verify_ok=False, verify_error=str(err))

    pub_ok, pub_refusal, docs_changed = _apply_and_check_writer_change(
        ws.server_merged_dir / "posthog.com", ws.docs_repo_slug, wc
    )
    base_meta: dict[str, Any] = {
        "publication_check_ok": pub_ok,
        "publication_refusal": pub_refusal,
        "branch_outcome": branch_outcome,
        "docs_files_changed": docs_changed,
    }
    merged_ws, closed_ws = _server_workspace(ws.server_merged_dir, ws), _server_workspace(ws.server_closed_dir, ws)
    try:
        verify_out = cmd_verify(
            merged_ws,
            VerifyInput(
                product=PRODUCT_SLUG,
                run_id=ws.run_id,
                staged_path=staged_path,
                diff_path=ws.diff_path,
                docs_base=ws.docs_base_sha,
            ),
        )
    except FactsError as err:
        return ServerEvalOutcome(verify_ok=False, verify_error=str(err), **base_meta)

    pre_closed = snapshot_register_state(closed_ws.facts_dir)
    try:
        merged_out = _settle_outcome(merged_ws, ws, staged_path, pr_number, SettleOutcome.MERGED)
        _settle_outcome(closed_ws, ws, staged_path, pr_number, SettleOutcome.CLOSED)
    except FactsError as err:
        return ServerEvalOutcome(verify_ok=verify_out.ok, settle_error=str(err), **base_meta)

    settled_facts, settled_claims = snapshot_register_state(merged_ws.facts_dir)
    return ServerEvalOutcome(
        verify_ok=verify_out.ok and pub_ok,
        verify_error=pub_refusal,
        settle_merged_ok=len(merged_out.skipped) == 0,
        settle_closed_ok=snapshot_register_state(closed_ws.facts_dir) == pre_closed,
        settle_skipped_count=len(merged_out.skipped),
        bindings_count=len(staged.bindings),
        removed_claims_count=len(staged.removed_claims),
        granted_exceptions=tuple((e.rule, e.target) for e in merged_out.exceptions),
        proposed_codes=tuple(t.code for t in merged_out.facts if t.from_state.value == "proposed"),
        updated_codes=tuple(
            t.code for t in merged_out.facts if t.from_state.value != "proposed" and t.to_state.value == "fresh"
        ),
        retired_codes=tuple(t.code for t in merged_out.facts if t.to_state.value == "retired"),
        settled_facts=settled_facts,
        settled_claims=settled_claims,
        fact_diffs=_compute_piece_diffs(ws.baseline_facts, settled_facts, "code"),
        claim_diffs=_compute_piece_diffs(ws.baseline_claims, settled_claims, "claim_id"),
        **base_meta,
    )
