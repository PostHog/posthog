import logging
from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import F
from django.utils import timezone

from products.tasks.backend.exceptions import SandboxNotFoundError
from products.tasks.backend.logic.services.sandbox import get_sandbox_class_for_run_backend
from products.tasks.backend.logic.services.sandbox_usage import close_sandbox_session
from products.tasks.backend.models import SandboxProvisioningAttempt, SandboxSession

logger = logging.getLogger(__name__)

PROVISIONING_ATTEMPT_TAG = "provisioning_attempt_id"
SWEEP_GRACE = timedelta(hours=1)
SWEEP_BATCH_SIZE = 50


def start_provisioning_attempt(
    *, team_id: int, run_id: str, sandbox_backend: str, sandbox_id: str | None = None
) -> SandboxProvisioningAttempt:
    return SandboxProvisioningAttempt.objects.for_team(team_id).create(
        team_id=team_id, task_run_id=UUID(run_id), sandbox_backend=sandbox_backend, sandbox_id=sandbox_id
    )


def record_provisioned_sandbox(attempt: SandboxProvisioningAttempt, sandbox_id: str) -> None:
    SandboxProvisioningAttempt.objects.unscoped().filter(id=attempt.id).update(sandbox_id=sandbox_id)


def finish_provisioning_attempt(attempt_id: UUID) -> None:
    SandboxProvisioningAttempt.objects.unscoped().filter(id=attempt_id).delete()


def tear_down_provisioning_attempt(attempt: SandboxProvisioningAttempt) -> bool:
    sandbox_class = get_sandbox_class_for_run_backend(attempt.sandbox_backend)
    try:
        sandbox_ids = (
            [attempt.sandbox_id]
            if attempt.sandbox_id
            else sandbox_class.find_ids_by_tags({PROVISIONING_ATTEMPT_TAG: str(attempt.id)})
        )
        for sandbox_id in sandbox_ids:
            try:
                sandbox_class.get_by_id(sandbox_id).destroy()
            except SandboxNotFoundError:
                pass
            close_sandbox_session(sandbox_id, reason=SandboxSession.EndedReason.CLEANUP)
    except Exception:
        logger.warning(
            "sandbox_teardown_failed",
            extra={"provisioning_attempt_id": str(attempt.id), "sandbox_id": attempt.sandbox_id},
            exc_info=True,
        )
        SandboxProvisioningAttempt.objects.unscoped().filter(id=attempt.id).update(
            teardown_attempts=F("teardown_attempts") + 1
        )
        return False
    finish_provisioning_attempt(attempt.id)
    return True


def tear_down_earlier_attempts(*, team_id: int, run_id: str, since: datetime, before: datetime) -> None:
    pending = SandboxProvisioningAttempt.objects.for_team(team_id).filter(
        task_run_id=UUID(run_id), created_at__gte=since, created_at__lt=before
    )
    for attempt in pending:
        tear_down_provisioning_attempt(attempt)


def retry_pending_sandbox_teardowns() -> None:
    pending = SandboxProvisioningAttempt.objects.unscoped().filter(created_at__lt=timezone.now() - SWEEP_GRACE)
    for attempt in pending.order_by("teardown_attempts", "created_at")[:SWEEP_BATCH_SIZE]:
        tear_down_provisioning_attempt(attempt)
