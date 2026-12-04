"""Sandbox launch config and batched independent Judge evaluation for derived-knowledge runs."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from pydantic import TypeAdapter

from posthog.dataclasses import frozen

from products.tasks.backend.facade.contracts import SandboxRepositoryCloneSpec

from ...facts_cli.schema import (
    CheckAction,
    CheckInput,
    CheckOutput,
    FactsRegister,
    FactsWorkspace,
    GroomOutput,
    JudgeOutput,
    VerdictKind,
)
from ..facade.contracts import TriagedFactsState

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


@frozen
class DerivedLaunchArtifacts:
    internal_sandbox_env: Mapping[str, str]
    clone_specs: tuple[SandboxRepositoryCloneSpec, ...]
    extra_run_state: Mapping[str, object]
    state_entries: Mapping[str, object]
    prompt_section: str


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


def _sandbox_checkout_dir(repository: str) -> str:
    raise NotImplementedError


def build_standalone_facts_bytes() -> bytes:
    raise NotImplementedError


def build_derived_launch_artifacts(config: DerivedLaunchConfig) -> DerivedLaunchArtifacts:
    raise NotImplementedError


def _evaluate_stale_claims_in_memory(
    workspace: FactsWorkspace,
    register: FactsRegister,
    product: str,
    stale_claim_ids: tuple[str, ...],
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None,
) -> tuple[tuple[JudgeOutput, ...], int]:
    raise NotImplementedError


def _evaluate_groom_claims_in_memory(
    register: FactsRegister,
    product: str,
    unverified_ids: tuple[str, ...],
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None,
) -> tuple[tuple[GroomOutput, ...], int]:
    raise NotImplementedError


@frozen
class _TriagedStateSummary:
    triaged: TriagedFactsState
    impacted_pages: tuple[str, ...]
    needs_writer: bool


def _summarize_triaged_state(register: FactsRegister, unmapped_files: tuple[str, ...]) -> _TriagedStateSummary:
    raise NotImplementedError


def run_independent_facts_judge(
    *,
    workspace: FactsWorkspace,
    check_input: CheckInput,
    claim_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
    groom_evaluator: Callable[[str, str], tuple[VerdictKind, str]] | None = None,
) -> DerivedMergeDecision:
    raise NotImplementedError
