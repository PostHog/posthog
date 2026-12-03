import uuid
import contextlib
from dataclasses import is_dataclass
from enum import StrEnum
from typing import Any

from django.conf import settings

from prometheus_client import Counter
from pydantic import BaseModel
from temporalio import activity
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput, Interceptor

from posthog.organization_admission import admission as organization_admission
from posthog.organization_admission.admission import Admission, AdmissionUnavailable
from posthog.temporal.common.interceptor import ALL_TASK_QUEUES


class AdmissionMode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"


ADMISSION_CHECKS = Counter(
    "temporal_organization_admission_checks",
    "Activities checked against their organization's deactivation state, by the outcome of the check.",
    labelnames=["task_queue", "activity_type", "outcome"],
)

ADMISSION_REFRESHES = Counter(
    "temporal_organization_admission_refreshes",
    "Background reloads of the set of deactivated organizations and their teams, by outcome.",
    labelnames=["outcome"],
)

_SHADOW_OUTCOMES = {
    Admission.ADMITTED: "admitted",
    Admission.DEACTIVATED: "would_skip",
    Admission.UNRESOLVED: "unresolved",
}


def _tenant_of(input: ExecuteActivityInput) -> tuple[int | None, uuid.UUID | str | None]:
    if not (len(input.args) == 1 and (is_dataclass(input.args[0]) or isinstance(input.args[0], BaseModel))):
        return None, None
    team_id = getattr(input.args[0], "team_id", None)
    organization_id = getattr(input.args[0], "organization_id", None)
    return (
        team_id if isinstance(team_id, int) and not isinstance(team_id, bool) and team_id > 0 else None,
        organization_id if isinstance(organization_id, uuid.UUID | str) else None,
    )


def _record_reload(error: Exception | None) -> None:
    ADMISSION_REFRESHES.labels(outcome="failed" if error else "succeeded").inc()


def _shadow_outcome(input: ExecuteActivityInput) -> str:
    team_id, organization_id = _tenant_of(input)
    try:
        admission = organization_admission.ORGANIZATION_ADMISSION.check(
            team_id=team_id, organization_id=organization_id
        )
    except AdmissionUnavailable:
        return "unavailable"
    return _SHADOW_OUTCOMES[admission]


def _record_shadow_admission(input: ExecuteActivityInput) -> None:
    try:
        outcome = _shadow_outcome(input)
    except Exception:
        outcome = "error"
    with contextlib.suppress(Exception):
        info = activity.info()
        ADMISSION_CHECKS.labels(task_queue=info.task_queue, activity_type=info.activity_type, outcome=outcome).inc()


class _OrganizationAdmissionActivityInterceptor(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, mode: AdmissionMode) -> None:
        super().__init__(next)
        self._mode = mode

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        if self._mode is AdmissionMode.SHADOW:
            _record_shadow_admission(input)
        return await super().execute_activity(input)


class OrganizationAdmissionInterceptor(Interceptor):
    task_queue = ALL_TASK_QUEUES

    def __init__(self) -> None:
        self._mode = AdmissionMode(settings.TEMPORAL_ORGANIZATION_ADMISSION_MODE)
        if self._mode is AdmissionMode.SHADOW:
            organization_admission.ORGANIZATION_ADMISSION.start_reloading(_record_reload)

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _OrganizationAdmissionActivityInterceptor(super().intercept_activity(next), self._mode)
