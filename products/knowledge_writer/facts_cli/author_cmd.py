"""Writer-owned `propose`, `edit`, `retire`, `bind`, `contest`, and `export` command handlers."""

from __future__ import annotations

from .docsmap import (
    BindBatchOutput as BindBatchOutput,
    BindDraftInput as BindDraftInput,
    BindInput as BindInput,
    BindOutput as BindOutput,
)
from .schema import (
    Claim,
    ClaimState,
    ContestInput as ContestInput,
    ContestOutput as ContestOutput,
    EditBatchOutput as EditBatchOutput,
    EditDraftInput as EditDraftInput,
    EditInput as EditInput,
    EditOutput as EditOutput,
    ExportInput as ExportInput,
    ExportOutput as ExportOutput,
    Fact,
    FactsRegister,
    FactState,
    FactsWorkspace,
    Pin,
    PinSpec,
    ProposeBatchOutput as ProposeBatchOutput,
    ProposeDraftInput as ProposeDraftInput,
    ProposeInput as ProposeInput,
    ProposeOutput as ProposeOutput,
    RetireInput as RetireInput,
    RetireOutput as RetireOutput,
)
from .staged import StagedFactsChange

_EDIT_ALLOWED_STATES: frozenset[FactState] = frozenset(
    {FactState.RECHECK, FactState.STALE, FactState.GONE, FactState.UPDATING}
)


def _merge_contradicted(cur: StagedFactsChange, register: FactsRegister, claim_ids: tuple[str, ...]) -> tuple[str, ...]:
    raise NotImplementedError


def ensure_staged_run(register: FactsRegister, run_id: str) -> StagedFactsChange:
    raise NotImplementedError


def _verify_pin_specs(
    workspace: FactsWorkspace, register: FactsRegister, specs: tuple[PinSpec, ...]
) -> tuple[Pin, ...]:
    raise NotImplementedError


def _propose_single_fact(
    workspace: FactsWorkspace, register: FactsRegister, run_id: str, draft: ProposeDraftInput
) -> ProposeOutput:
    raise NotImplementedError


def cmd_propose(workspace: FactsWorkspace, payload: ProposeInput) -> ProposeOutput | ProposeBatchOutput:
    raise NotImplementedError


def _edit_single_fact(
    workspace: FactsWorkspace, register: FactsRegister, run_id: str, draft: EditDraftInput
) -> EditOutput:
    raise NotImplementedError


def cmd_edit(workspace: FactsWorkspace, payload: EditInput) -> EditOutput | EditBatchOutput:
    raise NotImplementedError


def _verify_symbol_absent_at_head(workspace: FactsWorkspace, fact: Fact) -> None:
    raise NotImplementedError


def cmd_retire(workspace: FactsWorkspace, payload: RetireInput) -> RetireOutput:
    raise NotImplementedError


def _line_text_from_page(workspace: FactsWorkspace, page: str, line_num: int) -> str:
    raise NotImplementedError


def _resolve_existing_bind_claim(
    register: FactsRegister, page: str, norm_page: str, draft: BindDraftInput
) -> Claim | None:
    raise NotImplementedError


def _compute_bind_state(
    existing: Claim | None, draft: BindDraftInput, run_id: str | None
) -> tuple[ClaimState, str | None]:
    raise NotImplementedError


def _bind_single_claim(
    workspace: FactsWorkspace, register: FactsRegister, page: str, run_id: str | None, draft: BindDraftInput
) -> BindOutput:
    raise NotImplementedError


def cmd_bind(workspace: FactsWorkspace, payload: BindInput) -> BindOutput | BindBatchOutput:
    raise NotImplementedError


def cmd_contest(workspace: FactsWorkspace, payload: ContestInput) -> ContestOutput:
    raise NotImplementedError


def cmd_export(workspace: FactsWorkspace, payload: ExportInput) -> ExportOutput:
    raise NotImplementedError
