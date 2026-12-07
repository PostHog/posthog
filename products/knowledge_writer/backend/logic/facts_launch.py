"""Sandbox launch config and batched independent Judge evaluation for derived-knowledge runs."""

from __future__ import annotations

import hashlib
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

import yaml
from pydantic import TypeAdapter

from posthog.dataclasses import frozen

from products.tasks.backend.facade.contracts import SandboxRepositoryCloneSpec, SandboxRunExecutionState
from products.tasks.backend.facade.sandbox import sandbox_repo_path

from ...facts_cli import build_facts_cli
from ...facts_cli.check_cmd import apply_check_in_memory, apply_groom_verdicts_in_memory, apply_judge_verdict_in_memory
from ...facts_cli.cli import check_caller_role
from ...facts_cli.codes import load_register, resolve_facts_root, save_register
from ...facts_cli.docsmap import save_docsmap_json
from ...facts_cli.schema import (
    FACTS_DOCS_BASE_ENV,
    FACTS_STAGE_ENV,
    FACTS_TRIAGED_STATE_ENV,
    CallerRole,
    CheckAction,
    CheckInput,
    CheckOutput,
    ClaimState,
    FactsRegister,
    FactState,
    FactsWorkspace,
    GroomInput,
    GroomOutput,
    GroomVerdictInput,
    JudgeInput,
    JudgeOutput,
    VerdictKind,
)
from ..facade.contracts import TriagedFactsState
from . import facts_limits
from .records import (
    BASE_SHA_STATE_KEY,
    FACTS_BASE_BRANCH_STATE_KEY,
    FACTS_BASE_SHA_STATE_KEY,
    FACTS_HEAD_BRANCH_STATE_KEY,
    FACTS_RUN_ID_STATE_KEY,
    HEAD_BRANCH_STATE_KEY,
    PRODUCT_SLUG_STATE_KEY,
    PUBLISH_STAGE_STATE_KEY,
)

FACTS_SANDBOX_SCRIPT_PATH = "/opt/posthog/scripts/facts"
_triaged_facts_adapter = TypeAdapter(TriagedFactsState)


@frozen
class DerivedLaunchConfig:
    product_slug: str
    facts_repository: str
    facts_base_sha: str
    docs_repository: str
    docs_base_sha: str
    source_repository: str
    source_commit_sha: str
    dedupe_id: str
    run_id: str
    facts_branch: str = "main"
    triaged_facts: TriagedFactsState | None = None
    facts_writes: bool = True


@frozen
class DerivedLaunchArtifacts:
    internal_sandbox_env: Mapping[str, str]
    clone_specs: tuple[SandboxRepositoryCloneSpec, ...]
    extra_run_state: Mapping[str, object]
    state_entries: Mapping[str, object]
    prompt_section: str
    triaged_facts_spill_bytes: bytes | None = None


@frozen
class DerivedMergeDecision:
    action: CheckAction
    needs_writer: bool
    needs_facts_publish: bool
    product_slug: str
    check_output: CheckOutput
    judge_outputs: tuple[JudgeOutput, ...] = ()
    groom_outputs: tuple[GroomOutput, ...] = ()
    llm_calls: int = 0
    triaged_facts: TriagedFactsState = TriagedFactsState()
    impacted_pages: tuple[str, ...] = ()
    cross_product_dirty: bool = False


def additional_cross_repo_clone_specs(
    config: DerivedLaunchConfig,
) -> tuple[SandboxRepositoryCloneSpec, ...]:
    # TODO(kw-facts-cross-repo): When cross-product `facts impact` or `check` reaches pins in
    # another repository from `repos.yml` outside `config.source_repository`, return read-only
    # `SandboxRepositoryCloneSpec` entries here and expose `<REPO_KEY>_SOURCE_DIR` in
    # `internal_sandbox_env` so the writer can spot-check external source code before editing.
    _ = config
    return ()


def build_standalone_facts_bytes() -> bytes:
    source_dir = Path(build_facts_cli.__file__).resolve().parent
    yaml_dir = Path(yaml.__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp, "facts")
        build_facts_cli.build_bundle(source_dir=source_dir, yaml_source=yaml_dir, output=out_path)
        return out_path.read_bytes()


def _facts_cli_preamble(config: DerivedLaunchConfig) -> str:
    stage = "`FACTS_STAGE=writer`, " if config.facts_writes else ""
    return (
        f"Use the `{FACTS_SANDBOX_SCRIPT_PATH}` CLI on PATH for product `{config.product_slug}` "
        f"(`FACTS_PRODUCT`, {stage}`FACTS_RUN_ID={config.run_id}`, `FACTS_DOCS_BASE`, "
        "`FACTS_DIFF`, and `FACTS_TRIAGED_STATE` are pre-set)."
    )


def _derived_writer_prompt_section(config: DerivedLaunchConfig) -> str:
    return (
        f"{_facts_cli_preamble(config)} "
        "Under `FACTS_STAGE=writer`, inspect the register with `facts query`, `facts impact`, and "
        "`FACTS_TRIAGED_STATE` (do not run `check`, `judge`, or `groom`). "
        "Facts index where to look, while the real repository code in `SOURCE_REPO_DIR` is the final source of truth. "
        "Before proposing, editing, retiring, or binding any fact or docs claim, read the actual symbol and enclosing "
        "gates (feature flags, cloud checks, permissions, SDK exports) in `SOURCE_REPO_DIR`. "
        "Reconcile invalidated facts first using `--pin <repo>:<path>#<symbol>` paired 1:1 with `--quote <verbatim>` "
        "(passing `--why` on every `facts bind`), edit docs in `DOCS_REPO_DIR`, attribute every new, changed, or "
        "removed piece with `facts bind` (using `facts contest` only with a concrete `SHOULD` reason), run "
        "`check-writer-change.py` and `facts export --out .git/facts-change.json` from `DOCS_REPO_DIR`, and upload "
        "`facts-change.json` (plus `writer-change.json` when docs files changed)."
    )


def _register_reader_prompt_section(config: DerivedLaunchConfig) -> str:
    return (
        f"{_facts_cli_preamble(config)} "
        "This run reads the register and never changes it: run only `facts query` and `facts impact`, "
        "alongside `FACTS_TRIAGED_STATE`, and do not export or upload `facts-change.json`. "
        "Facts index where to look, while the real repository code in `SOURCE_REPO_DIR` is the final source of truth: "
        "before editing a docs page in `DOCS_REPO_DIR`, read the actual symbol and enclosing gates "
        "(feature flags, cloud checks, permissions, SDK exports) in `SOURCE_REPO_DIR`."
    )


def build_derived_launch_artifacts(config: DerivedLaunchConfig) -> DerivedLaunchArtifacts:
    docs_dir = sandbox_repo_path(config.docs_repository.strip("/"))
    facts_dir = sandbox_repo_path(config.facts_repository.strip("/"))
    source_dir = sandbox_repo_path(config.source_repository.strip("/"))

    writer_stage_env = {FACTS_STAGE_ENV: CallerRole.WRITER.value} if config.facts_writes else {}
    internal_env: dict[str, str] = {
        **writer_stage_env,
        "FACTS_RUN_ID": config.run_id,
        "FACTS_PRODUCT": config.product_slug,
        "FACTS_BRANCH": config.facts_branch,
        FACTS_DOCS_BASE_ENV: config.docs_base_sha,
        "KW_PRODUCT_SLUG": config.product_slug,
        "DOCS_REPO_DIR": docs_dir,
        "FACTS_REPO_DIR": facts_dir,
        "SOURCE_REPO_DIR": source_dir,
    }
    triaged_spill: bytes | None = None
    if config.triaged_facts is not None:
        raw_triaged = _triaged_facts_adapter.dump_json(config.triaged_facts)
        if len(raw_triaged) <= facts_limits.MAX_TRIAGED_ENV_BYTES:
            internal_env[FACTS_TRIAGED_STATE_ENV] = raw_triaged.decode("utf-8")
        else:
            triaged_spill = raw_triaged

    clone_specs = (
        SandboxRepositoryCloneSpec(
            repository=config.docs_repository,
            commit_sha=config.docs_base_sha,
            shallow=True,
            blobless=False,
        ),
        SandboxRepositoryCloneSpec(
            repository=config.facts_repository,
            commit_sha=config.facts_base_sha,
            branch=config.facts_branch,
            shallow=True,
            blobless=False,
        ),
        SandboxRepositoryCloneSpec(
            repository=config.source_repository,
            commit_sha=config.source_commit_sha,
            shallow=True,
            blobless=True,
        ),
        *additional_cross_repo_clone_specs(config),
    )
    execution_state = SandboxRunExecutionState(
        internal_sandbox_env=internal_env,
        repository_clone_specs=clone_specs,
        overlap_clone_boot_enabled=False,
        fail_on_any_clone_failure=True,
    )
    run_token = hashlib.sha256(config.dedupe_id.encode("utf-8")).hexdigest()[:12]
    register_writer_state_entries: dict[str, object] = {
        PRODUCT_SLUG_STATE_KEY: config.product_slug,
        FACTS_BASE_SHA_STATE_KEY: config.facts_base_sha,
        FACTS_BASE_BRANCH_STATE_KEY: config.facts_branch,
        FACTS_HEAD_BRANCH_STATE_KEY: f"knowledge-writer/facts-{config.product_slug}-{run_token}",
        FACTS_RUN_ID_STATE_KEY: config.run_id,
        HEAD_BRANCH_STATE_KEY: f"knowledge-writer/docs-{run_token}",
        BASE_SHA_STATE_KEY: config.docs_base_sha,
        PUBLISH_STAGE_STATE_KEY: "queued",
    }
    return DerivedLaunchArtifacts(
        internal_sandbox_env=internal_env,
        clone_specs=clone_specs,
        extra_run_state=execution_state.to_state_entries(),
        state_entries=register_writer_state_entries if config.facts_writes else {},
        prompt_section=(
            _derived_writer_prompt_section(config) if config.facts_writes else _register_reader_prompt_section(config)
        ),
        triaged_facts_spill_bytes=triaged_spill,
    )


def _evaluate_stale_claims_in_memory(
    workspace: FactsWorkspace,
    register: FactsRegister,
    product: str,
    stale_claim_ids: tuple[str, ...],
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None,
) -> tuple[tuple[JudgeOutput, ...], int]:
    if not stale_claim_ids or claim_evaluator is None:
        return (), 0
    outputs: list[JudgeOutput] = []
    for cid in stale_claim_ids:
        claim = register.claims.get(cid)
        verdict, reason = claim_evaluator(cid, claim.text if claim else "")
        outputs.append(
            apply_judge_verdict_in_memory(
                workspace,
                register,
                JudgeInput(product=product, claim_id=cid, verdict=verdict, reason=reason),
            )
        )
    return tuple(outputs), len(outputs)


def _evaluate_groom_claims_in_memory(
    register: FactsRegister,
    product: str,
    unverified_ids: tuple[str, ...],
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None,
) -> tuple[tuple[GroomOutput, ...], int]:
    if not unverified_ids or groom_evaluator is None:
        return (), 0
    capped = unverified_ids[: facts_limits.MAX_INLINE_GROOM_CLAIMS]
    verdict_items: list[GroomVerdictInput] = []
    for cid in capped:
        claim = register.claims.get(cid)
        verdict, reason = groom_evaluator(cid, claim.text if claim else "")
        verdict_items.append(GroomVerdictInput(claim_id=cid, verdict=verdict, reason=reason))
    outputs = apply_groom_verdicts_in_memory(
        register,
        GroomInput(product=product, verdicts=tuple(verdict_items), batch=True),
    )
    return outputs, len(verdict_items)


def _hydrate_cross_product_registers(
    workspace: FactsWorkspace,
    product: str,
    check_out: CheckOutput,
) -> dict[str, FactsRegister]:
    cross_registers: dict[str, FactsRegister] = {}
    for rc in check_out.claims.reached:
        if not rc.product or rc.product == product:
            continue
        other_reg = cross_registers.get(rc.product)
        if other_reg is None:
            other_reg = load_register(
                workspace.facts_dir,
                rc.product,
                include_codes=False,
                include_claims=True,
                include_seams=False,
            )
            cross_registers[rc.product] = other_reg
        existing = other_reg.claims.get(rc.claim_id)
        if existing is not None and existing.state == ClaimState.FRESH:
            other_reg.claims[rc.claim_id] = replace(existing, state=ClaimState.STALE, prev_state=ClaimState.FRESH)
    return cross_registers


@frozen
class _CrossRegisterEvaluation:
    outputs: tuple[JudgeOutput, ...]
    llm_calls: int
    dirty: bool


def _evaluate_and_save_cross_registers(
    workspace: FactsWorkspace,
    cross_registers: Mapping[str, FactsRegister],
    remaining_budget: int,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None,
    role: CallerRole,
) -> _CrossRegisterEvaluation:
    if not cross_registers:
        return _CrossRegisterEvaluation(outputs=(), llm_calls=0, dirty=False)
    facts_root = resolve_facts_root(workspace.facts_dir)
    all_outputs: list[JudgeOutput] = []
    total_calls = 0
    budget = max(0, remaining_budget)
    for other_product, other_reg in sorted(cross_registers.items()):
        if budget > 0 and claim_evaluator is not None:
            stale_ids = tuple(sorted(c.claim_id for c in other_reg.claims.values() if c.state == ClaimState.STALE))[
                :budget
            ]
            if stale_ids:
                check_caller_role(role, "judge")
                outs, calls = _evaluate_stale_claims_in_memory(
                    workspace, other_reg, other_product, stale_ids, claim_evaluator
                )
                all_outputs.extend(outs)
                total_calls += calls
                budget -= calls
        save_docsmap_json(facts_root, other_reg)
    return _CrossRegisterEvaluation(outputs=tuple(all_outputs), llm_calls=total_calls, dirty=True)


@frozen
class _TriagedStateSummary:
    triaged: TriagedFactsState
    impacted_pages: tuple[str, ...]
    needs_writer: bool


def _summarize_triaged_state(
    register: FactsRegister,
    check_out: CheckOutput,
    *,
    judge_overflow_count: int,
) -> _TriagedStateSummary:
    cap = facts_limits.MAX_TRIAGED_ITEMS_PER_BUCKET
    recheck = tuple(sorted(f.code for f in register.facts.values() if f.state == FactState.RECHECK))[:cap]
    stale_facts = tuple(sorted(f.code for f in register.facts.values() if f.state == FactState.STALE))[:cap]
    gone_facts = tuple(sorted(f.code for f in register.facts.values() if f.state == FactState.GONE))[:cap]
    stale_claims = tuple(
        sorted(
            c.claim_id for c in register.claims.values() if c.state in (ClaimState.STALE, ClaimState.UNVERIFIED_HUMAN)
        )
    )[:cap]
    contradicted = tuple(sorted(c.claim_id for c in register.claims.values() if c.state == ClaimState.CONTRADICTED))[
        :cap
    ]
    unmapped_files = check_out.unmapped_files[:cap]
    unmapped_symbols = tuple(f"{sym.path}#{sym.symbol}" for sym in check_out.unmapped_symbols)[:cap]
    pages = tuple(
        sorted(
            {
                c.page
                for c in register.claims.values()
                if c.page and c.state in (ClaimState.CONTRADICTED, ClaimState.STALE, ClaimState.UNVERIFIED_HUMAN)
            }
        )
    )
    needs_writer = bool(contradicted or stale_claims or stale_facts or gone_facts or unmapped_files or unmapped_symbols)
    return _TriagedStateSummary(
        triaged=TriagedFactsState(
            recheck_facts=recheck,
            stale_facts=stale_facts,
            gone_facts=gone_facts,
            stale_claims=stale_claims,
            contradicted_claims=contradicted,
            unmapped_files=unmapped_files,
            unmapped_symbols=unmapped_symbols,
            judge_overflow_count=judge_overflow_count,
        ),
        impacted_pages=pages,
        needs_writer=needs_writer,
    )


def run_independent_facts_judge(
    *,
    workspace: FactsWorkspace,
    check_input: CheckInput,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
) -> DerivedMergeDecision:
    role = workspace.role or CallerRole.JUDGE
    check_caller_role(role, "check")
    register = load_register(
        workspace.facts_dir,
        check_input.product,
        include_codes=False,
        include_claims=True,
        include_seams=False,
        triaged_state_json=workspace.triaged_state_json,
    )
    check_out, dirty = apply_check_in_memory(workspace, register, check_input)
    cross_registers = _hydrate_cross_product_registers(workspace, check_input.product, check_out)
    all_stale_ids = tuple(sorted(c.claim_id for c in register.claims.values() if c.state == ClaimState.STALE))
    all_unverified_ids = tuple(
        sorted(c.claim_id for c in register.claims.values() if c.state == ClaimState.UNVERIFIED_HUMAN)
    )

    if check_out.action == CheckAction.NOOP and not all_stale_ids and not all_unverified_ids and not cross_registers:
        return DerivedMergeDecision(
            action=CheckAction.NOOP,
            needs_writer=False,
            needs_facts_publish=False,
            product_slug=check_input.product,
            check_output=check_out,
        )
    if (
        check_out.action == CheckAction.TIP_BUMP_ONLY
        and not all_stale_ids
        and not all_unverified_ids
        and not cross_registers
    ):
        if dirty:
            save_register(workspace.facts_dir, register)
        return DerivedMergeDecision(
            action=CheckAction.TIP_BUMP_ONLY,
            needs_writer=False,
            needs_facts_publish=True,
            product_slug=check_input.product,
            check_output=check_out,
        )

    inline_cap = facts_limits.MAX_INLINE_JUDGE_CLAIMS
    inline_stale = all_stale_ids[:inline_cap]
    judge_overflow_count = max(0, len(all_stale_ids) - len(inline_stale))
    if inline_stale and claim_evaluator is not None:
        check_caller_role(role, "judge")
    judge_outputs, judge_calls = _evaluate_stale_claims_in_memory(
        workspace, register, check_input.product, inline_stale, claim_evaluator
    )
    cross_eval = _evaluate_and_save_cross_registers(
        workspace, cross_registers, inline_cap - len(inline_stale), claim_evaluator, role
    )
    if all_unverified_ids and groom_evaluator is not None:
        check_caller_role(role, "groom")
    groom_outputs, groom_calls = _evaluate_groom_claims_in_memory(
        register, check_input.product, all_unverified_ids, groom_evaluator
    )
    if dirty or judge_outputs or groom_outputs:
        save_register(workspace.facts_dir, register)

    summary = _summarize_triaged_state(register, check_out, judge_overflow_count=judge_overflow_count)
    all_judge_outputs = (*judge_outputs, *cross_eval.outputs)
    needs_facts_publish = bool(
        summary.needs_writer
        or check_out.tip_bumped > 0
        or any(j.refreshed_facts for j in all_judge_outputs)
        or groom_outputs
        or cross_eval.dirty
    )
    return DerivedMergeDecision(
        action=check_out.action,
        needs_writer=summary.needs_writer,
        needs_facts_publish=needs_facts_publish,
        product_slug=check_input.product,
        check_output=check_out,
        judge_outputs=all_judge_outputs,
        groom_outputs=groom_outputs,
        llm_calls=judge_calls + cross_eval.llm_calls + groom_calls,
        triaged_facts=summary.triaged,
        impacted_pages=summary.impacted_pages,
        cross_product_dirty=cross_eval.dirty,
    )
