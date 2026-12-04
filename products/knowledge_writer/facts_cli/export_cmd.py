"""Writer-owned `contest` and `export` command handlers."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from . import limits
from .cmd_paths import (
    ensure_staged_run,
    load_writer_register,
    raise_if_staged_invalid,
    repo_root_for_workspace,
    resolve_cli_file_path,
    validate_optional_diff,
)
from .codes import register_lock, save_register
from .docsmap import resolve_claim_id
from .git_io import collect_changed_doc_paths, resolve_git_commit_sha
from .rules import CONTESTABLE_RULES, format_refusal
from .schema import (
    ContestInput,
    ContestOutput,
    ExportInput,
    ExportOutput,
    FactsValidationError,
    FactsWorkspace,
    StagedException,
)
from .staged import (
    StagedFactEdit,
    StagedFactProposal,
    StagedFactsChange,
    VerifiedQuoteEntry,
    collect_git_staged_files,
    dump_staged_change,
)
from .validate import ValidationMode, validate_staged_form


def cmd_contest(workspace: FactsWorkspace, payload: ContestInput) -> ContestOutput:
    with register_lock(workspace.facts_dir, payload.product):
        register = load_writer_register(workspace, payload.product)
        cur = ensure_staged_run(register, payload.run_id)
        target = (
            (resolve_claim_id(register, payload.target) or payload.target)
            if payload.rule != "outside-roots"
            else payload.target
        )
        kept = [e for e in cur.exceptions if not (e.rule == payload.rule and e.target in (payload.target, target))]
        if payload.withdraw:
            register.staged_runs[payload.run_id] = replace(cur, exceptions=tuple(kept))
            if (
                (cl := register.claims.get(target)) is not None
                and cl.pending_run_id == payload.run_id
                and cl.exception == payload.rule
            ):
                register.claims[target] = replace(cl, exception=None)
            save_register(workspace.facts_dir, register)
            return ContestOutput(run_id=payload.run_id, rule=payload.rule, target=target, why="", withdrawn=True)
        if payload.rule not in CONTESTABLE_RULES:
            raise FactsValidationError(format_refusal("cannot-waive", payload.rule))
        if not payload.why.strip():
            raise FactsValidationError(format_refusal("reason-required", target))
        next_excs = (*kept, StagedException(rule=payload.rule, target=target, why=payload.why))
        register.staged_runs[payload.run_id] = replace(cur, exceptions=next_excs)
        save_register(workspace.facts_dir, register)
    return ContestOutput(run_id=payload.run_id, rule=payload.rule, target=target, why=payload.why, withdrawn=False)


def _validate_prepopulated_files(staged: StagedFactsChange) -> None:
    for item in staged.files:
        if not item.content_b64:
            continue
        try:
            decoded = base64.b64decode(item.content_b64, validate=True)
        except ValueError as err:
            raise FactsValidationError(f"Invalid base64 content in staged file {item.path}: {err}") from err
        if len(decoded) > limits.MAX_FACTS_FILE_BYTES:
            raise FactsValidationError(
                f"Staged file {item.path} exceeds {limits.MAX_FACTS_FILE_BYTES} bytes ({len(decoded)} bytes)."
            )


def _has_modified_docs(workspace: FactsWorkspace, docs_base: str | None) -> bool:
    if not docs_base or not workspace.docs_dir.is_dir():
        return False
    resolved_sha = resolve_git_commit_sha(workspace.docs_dir, docs_base, label="docs-base-present")
    return bool(collect_changed_doc_paths(workspace.docs_dir, resolved_sha))


def _resolve_branch_outcome(workspace: FactsWorkspace, cur: StagedFactsChange, docs_base: str | None) -> str:
    if not cur.bindings and not cur.removed_claims and not _has_modified_docs(workspace, docs_base):
        return "facts_only"
    return "facts_and_docs"


def cmd_export(workspace: FactsWorkspace, payload: ExportInput) -> ExportOutput:
    repo_root = repo_root_for_workspace(workspace)
    target_out = resolve_cli_file_path(payload.out_path, repo_root=Path.cwd(), label="export output")
    resolved_diff = validate_optional_diff(workspace, payload.diff_path)
    register = load_writer_register(workspace, payload.product)
    cur = ensure_staged_run(register, payload.run_id)
    staged_items: Sequence[StagedFactProposal | StagedFactEdit] = (*cur.proposed, *cur.updating)
    verified_quotes = tuple(
        VerifiedQuoteEntry(code=item.code, repo=pin.repo, path=pin.path, quote=pin.quote)
        for item in staged_items
        for pin in item.pins
    )
    final_staged = replace(cur, verified_quotes=verified_quotes, contradicted_claims=cur.contradicted_claims)
    val_res = validate_staged_form(
        workspace,
        register,
        final_staged,
        mode=ValidationMode.EXPORT,
        diff_path=resolved_diff,
        docs_base=payload.docs_base,
    )
    raise_if_staged_invalid(val_res, register, final_staged)
    final_staged = replace(final_staged, branch_outcome=_resolve_branch_outcome(workspace, cur, payload.docs_base))
    if final_staged.files:
        _validate_prepopulated_files(final_staged)
    else:
        base_sha, patches = collect_git_staged_files(repo_root, register.product)
        final_staged = replace(final_staged, base_sha=final_staged.base_sha or base_sha, files=patches)
    dump_staged_change(final_staged, target_out)
    if (out_size := target_out.stat().st_size) > limits.MAX_FACTS_CHANGE_BYTES:
        target_out.unlink(missing_ok=True)
        raise FactsValidationError(
            f"Exported staged change exceeds {limits.MAX_FACTS_CHANGE_BYTES} bytes ({out_size} bytes)."
        )
    return ExportOutput(
        run_id=payload.run_id,
        out=str(target_out),
        proposed=tuple(p.code for p in final_staged.proposed),
        updating=tuple(e.code for e in final_staged.updating),
        retired=tuple(r.code for r in final_staged.retired),
        bindings=tuple(b.claim_id for b in final_staged.bindings),
    )
