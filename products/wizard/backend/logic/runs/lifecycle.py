from dataclasses import replace
from datetime import datetime
from functools import partial
from uuid import UUID

from django.db import transaction as database_transaction
from django.utils import timezone

import structlog
from pydantic import JsonValue

from posthog.models import Team, User
from posthog.paging import Page, PageRequest

from products.wizard.backend.facade.config import DEFAULT_WIZARD_VERSION
from products.wizard.backend.facade.contracts import (
    CreateWizardRunInput,
    GitRepositoryWorkspace,
    ListWizardRunsInput,
    LocalFolderWorkspace,
    UpdateWizardRunTaskInput,
    WizardRunCreationResult,
    WizardRunDTO,
    WizardRunTaskDTO,
)
from products.wizard.backend.facade.enums import (
    WizardRunEnvironment,
    WizardRunErrorCode,
    WizardRunStage,
    WizardRunStatus,
    WizardTaskStatus,
)
from products.wizard.backend.facade.errors import (
    IllegalStatusTransitionError,
    InvalidWorkspaceEnvironmentError,
    MissingWizardRunIdempotencyKeyError,
    WizardAppSelectionNotPendingError,
    WizardProgramEnvironmentNotSupportedError,
    WizardRunIdempotencyConflictError,
)
from products.wizard.backend.logic import registry as registry_service
from products.wizard.backend.logic.runs import (
    app_selection,
    cancellation as cancellation_service,
    store,
)
from products.wizard.backend.logic.runs.admission import enforce_cloud_run_creation_policy, lock_cloud_run_creation
from products.wizard.backend.logic.runs.dispatch import (
    dispatch_created_cloud_wizard_run_to_temporal_worker,
    signal_app_picked,
)
from products.wizard.backend.logic.runs.errors import WizardRunDispatchError
from products.wizard.backend.logic.runs.fingerprints import create_run_request_fingerprint
from products.wizard.backend.logic.runs.repository_access import authorize_git_repository_access
from products.wizard.backend.logic.runs.transitions import transition
from products.wizard.backend.observability.service import wizard_observability as run_observability
from products.wizard.backend.observability.tracing import annotate_run_span, wizard_span

logger = structlog.get_logger(__name__)


def create_run(params: CreateWizardRunInput) -> WizardRunDTO:
    return create_run_with_result(params).run


@wizard_span("wizard.run.create")
def create_run_with_result(params: CreateWizardRunInput) -> WizardRunCreationResult:
    match params.environment, params.workspace:
        case WizardRunEnvironment.LOCAL, LocalFolderWorkspace():
            pass
        case WizardRunEnvironment.CLOUD, GitRepositoryWorkspace():
            pass
        case _:
            raise InvalidWorkspaceEnvironmentError

    request_fingerprint: str | None = None
    is_cloud_run = params.environment == WizardRunEnvironment.CLOUD

    if is_cloud_run:
        if params.idempotency_key is None:
            raise MissingWizardRunIdempotencyKeyError

        request_fingerprint = create_run_request_fingerprint(params)

        existing = store.get_run_by_idempotency_key(params.team_id, params.idempotency_key)

        if existing is not None:
            if store.get_request_fingerprint(params.team_id, existing.id) != request_fingerprint:
                raise WizardRunIdempotencyConflictError

            annotate_run_span(params.team_id, existing.id)
            return WizardRunCreationResult(run=existing, created=False)

    user = User.objects.only("distinct_id").get(id=params.created_by_id)
    team = Team.objects.only("organization_id").get(id=params.team_id)

    program = registry_service.get_program(
        program_id=params.program_id,
        distinct_id=user.distinct_id,
        organization_id=str(team.organization_id),
    )

    program = replace(program, wizard_version=params.wizard_version or DEFAULT_WIZARD_VERSION)

    if params.environment not in program.supported_environments:
        raise WizardProgramEnvironmentNotSupportedError

    if isinstance(params.workspace, GitRepositoryWorkspace):
        authorize_git_repository_access(params.team_id, params.workspace.repository)

    initial_status = (
        WizardRunStatus.RUNNING if params.environment == WizardRunEnvironment.LOCAL else WizardRunStatus.CREATED
    )

    with database_transaction.atomic():
        if is_cloud_run:
            lock_cloud_run_creation(params.team_id, params.created_by_id)
            enforce_cloud_run_creation_policy(params.team_id, params.created_by_id, params.idempotency_key)

        result = store.create_run(
            team_id=params.team_id,
            created_by_id=params.created_by_id,
            environment=params.environment,
            workspace=params.workspace,
            program=program,
            status=initial_status,
            idempotency_key=params.idempotency_key,
            request_fingerprint=request_fingerprint,
            takes_default_app=params.takes_default_app,
        )
        annotate_run_span(params.team_id, result.run.id)

        if not result.created and store.get_request_fingerprint(params.team_id, result.run.id) != request_fingerprint:
            raise WizardRunIdempotencyConflictError

        should_dispatch_wizard_run = is_cloud_run and result.created

        if should_dispatch_wizard_run:
            database_transaction.on_commit(
                partial(
                    _dispatch_cloud_run,
                    params.team_id,
                    result.run.id,
                ),
            )

    if is_cloud_run:
        result = WizardRunCreationResult(run=store.get_run(params.team_id, result.run.id), created=result.created)

    if result.created and not is_cloud_run:
        run_observability.run_created(result.run)

    return result


def _dispatch_cloud_run(team_id: int, run_id: UUID) -> None:
    run_observability.run_created(store.get_run(team_id, run_id))

    try:
        dispatch_created_cloud_wizard_run_to_temporal_worker(team_id, run_id)

    except WizardRunDispatchError as error:
        logger.exception(
            "wizard_run_dispatch_failed",
            team_id=team_id,
            run_id=str(run_id),
            exhausted=error.exhausted,
        )
        if error.exhausted:
            fail_run(team_id, run_id, error_code=WizardRunErrorCode.DISPATCH_FAILED.value)


def get_run(team_id: int, run_id: UUID) -> WizardRunDTO:
    return store.get_run(team_id, run_id)


def list_runs(params: ListWizardRunsInput, page: PageRequest) -> Page[WizardRunDTO]:
    return store.list_runs(params, page)


def start_run(team_id: int, run_id: UUID) -> WizardRunDTO:
    return transition_run(team_id, run_id, WizardRunStatus.RUNNING)


def complete_run(team_id: int, run_id: UUID) -> WizardRunDTO:
    return transition_run(team_id, run_id, WizardRunStatus.COMPLETED)


def fail_run(
    team_id: int,
    run_id: UUID,
    *,
    error_code: str | None = None,
) -> WizardRunDTO:
    return transition_run(team_id, run_id, WizardRunStatus.FAILED, error_code=error_code)


def cancel_run(team_id: int, run_id: UUID) -> WizardRunDTO:
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        previous = run
        next_status = transition(run.status, WizardRunStatus.CANCELLED)
        run = store.set_run_status(team_id, run_id, next_status, None)

        if previous.environment == WizardRunEnvironment.CLOUD:
            # Persist the cancellation intent in the same transaction as the status, so a crash
            # before dispatch still leaves the run in the recovery index. Send the Temporal cancel
            # only after the commit, since it is an external side effect.
            store.mark_cancellation_requested(team_id, run_id)
            database_transaction.on_commit(partial(cancellation_service.dispatch_cancellation, team_id, run_id))

    run_observability.run_transitioned(previous, run)
    return run


def request_cloud_run_cancellation(team_id: int, run_id: UUID) -> None:
    store.mark_cancellation_requested(team_id, run_id)
    cancellation_service.dispatch_cancellation(team_id, run_id)


def update_run_stage(team_id: int, run_id: UUID, stage: WizardRunStage) -> WizardRunDTO:
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        previous = run

        if run.status not in (WizardRunStatus.CREATED, WizardRunStatus.RUNNING):
            raise IllegalStatusTransitionError

        if run.stage == stage:
            return run

        run = store.set_run_stage(team_id, run_id, stage)

    run_observability.stage_changed(previous, run)

    return run


_ACTIVE_STATUSES = (WizardRunStatus.CREATED, WizardRunStatus.RUNNING)


def record_app_discovery_result(team_id: int, run_id: UUID, result: JsonValue) -> WizardRunDTO:
    """Stores the selection the wizard's discovery step produced. Raises ValueError for a result it cannot read."""
    selection = app_selection.selection_from_discovery(result, timezone.now())
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        if run.status not in _ACTIVE_STATUSES:
            raise IllegalStatusTransitionError
        if selection is not None and run.takes_default_app:
            selection = app_selection.settle(selection)
        return store.set_run_app_selection(team_id, run_id, selection)


def answer_app_selection(team_id: int, run_id: UUID, app: str) -> WizardRunDTO:
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        if run.app_selection is None or run.status not in _ACTIVE_STATUSES:
            raise WizardAppSelectionNotPendingError
        selection = app_selection.answer(run.app_selection, app)
        run = store.set_run_app_selection(team_id, run_id, selection)
        database_transaction.on_commit(partial(signal_app_picked, team_id, run_id))

    return run


def settle_app_selection(team_id: int, run_id: UUID) -> WizardRunDTO:
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        if run.app_selection is None:
            return run
        settled = app_selection.settle(run.app_selection)
        if settled == run.app_selection:
            return run
        return store.set_run_app_selection(team_id, run_id, settled)


def transition_run(
    team_id: int,
    run_id: UUID,
    next_status: WizardRunStatus,
    *,
    error_code: str | None = None,
) -> WizardRunDTO:
    with database_transaction.atomic():
        run = store.get_run_for_update(team_id, run_id)
        previous = run
        next_status = transition(run.status, next_status, error_code=error_code)
        run = store.set_run_status(team_id, run_id, next_status, error_code)

    run_observability.run_transitioned(previous, run)
    return run


def _compute_task_list_derived_fields(
    tasks: tuple[UpdateWizardRunTaskInput, ...],
    previous_tasks: tuple[WizardRunTaskDTO, ...],
    snapshot_timestamp: datetime,
) -> tuple[WizardRunTaskDTO, ...]:
    previous_by_title = {task.title: task for task in previous_tasks}
    updated_tasks = []
    for task in tasks:
        previous = previous_by_title.get(task.title)
        current = previous or WizardRunTaskDTO(
            title=task.title,
            status=task.status,
            created_at=snapshot_timestamp,
            started_at=None,
            completed_at=None,
            failed_at=None,
            error_message=None,
        )
        updated_tasks.append(
            replace(
                current,
                status=task.status,
                started_at=current.started_at
                or (snapshot_timestamp if task.status == WizardTaskStatus.RUNNING else None),
                completed_at=current.completed_at
                or (snapshot_timestamp if task.status == WizardTaskStatus.COMPLETED else None),
                failed_at=current.failed_at or (snapshot_timestamp if task.status == WizardTaskStatus.FAILED else None),
            )
        )
    return tuple(updated_tasks)


def update_run_task_list(
    team_id: int, run_id: UUID, tasks: tuple[UpdateWizardRunTaskInput, ...]
) -> tuple[WizardRunTaskDTO, ...]:
    with database_transaction.atomic():
        current_run = store.get_run_for_update(team_id, run_id)
        updated_tasks = _compute_task_list_derived_fields(tasks, current_run.tasks, timezone.now())
        updated_run = store.update_run_task_list(team_id, run_id, updated_tasks)
    return updated_run.tasks
