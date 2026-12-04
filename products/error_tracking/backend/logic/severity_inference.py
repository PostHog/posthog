from collections.abc import Mapping
from urllib.parse import urlparse
from uuid import UUID

from django.db import transaction
from django.utils import timezone

import structlog

from posthog.dataclasses import frozen
from posthog.models.activity_logging.activity_log import Change, Detail, log_activity

from products.error_tracking.backend.logic.team_flags import team_flag_enabled
from products.error_tracking.backend.models import ErrorTrackingIssue, sync_issues_to_clickhouse
from products.ml_inference.backend.facade import api as ml_inference
from products.ml_inference.backend.facade.contracts import (
    ChoiceAnswer,
    DecisionQuestion,
    DecisionRequest,
    DecisionResult,
)
from products.ml_inference.backend.facade.enums import DecisionQuestionType

logger = structlog.get_logger(__name__)

SEVERITY_INFERENCE_FLAG = "error-tracking-severity-inference"
SEVERITY_INFERENCE_MODEL = "posthog/hogference/jevk5-fp8-0.2"
# The Jev tagger renders the stack trace of its own request with this budget too. A tag gets its answer from the
# severity request or from the tagger's request, so both must read the same text.
SEVERITY_INFERENCE_MAX_TOKENS = 2000

_SEVERITY_QUESTION_ID = "severity"
_SEVERITY_QUESTION = DecisionQuestion(
    type=DecisionQuestionType.CHOICE,
    instructions="How severe is this error for the people using the application?",
    criteria={
        ErrorTrackingIssue.Severity.CRITICAL.value: "Crashes the app, loses data, or blocks a core flow such as sign-in, checkout or payment",
        ErrorTrackingIssue.Severity.HIGH.value: "Breaks a feature for the users who hit it, with no workaround",
        ErrorTrackingIssue.Severity.MEDIUM.value: "Degrades a feature, or the app recovers or retries on its own",
        ErrorTrackingIssue.Severity.LOW.value: "Noise with no user impact, such as expected errors, cancelled requests, or browser extension and third-party script errors",
    },
)


def severity_inference_enabled(team_id: int) -> bool:
    return team_flag_enabled(SEVERITY_INFERENCE_FLAG, team_id)


def build_exception_state(stacktrace: str, event_properties: dict[str, object]) -> str:
    lines = [stacktrace.rstrip("\n")]
    handled = mechanism_handled(event_properties)
    if handled is not None:
        lines.append(f"Handled by the application: {'yes' if handled else 'no'}")
    level = event_properties.get("$exception_level")
    if isinstance(level, str) and level:
        lines.append(f"Level: {level}")
    page = page_without_query(event_properties.get("$current_url"))
    if page:
        lines.append(f"Page: {page}")
    library = event_properties.get("$lib")
    if isinstance(library, str) and library:
        lines.append(f"SDK: {library}")
    return "\n".join(lines)


def first_exception(event_properties: dict[str, object]) -> dict[str, object]:
    exception_list = event_properties.get("$exception_list")
    if not isinstance(exception_list, list) or not exception_list or not isinstance(exception_list[0], dict):
        return {}
    return exception_list[0]


def mechanism_handled(event_properties: dict[str, object]) -> bool | None:
    # Same source as cymbal's severity heuristic: the first exception's mechanism, not `$exception_handled`.
    mechanism = first_exception(event_properties).get("mechanism")
    handled = mechanism.get("handled") if isinstance(mechanism, dict) else None
    return handled if isinstance(handled, bool) else None


def page_without_query(current_url: object) -> str | None:
    # URL userinfo, query strings, and fragments can carry secrets or personal data; the path names the feature.
    if not isinstance(current_url, str) or not current_url:
        return None
    try:
        parsed = urlparse(current_url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname:
        return None
    authority = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        authority = f"{authority}:{port}"
    return f"{authority}{parsed.path}"


def ask_severity(
    team_id: int,
    state: str,
    *,
    extra_questions: Mapping[str, DecisionQuestion] | None = None,
    timeout_seconds: float | None = None,
) -> DecisionResult:
    """Ask the decision model for a severity. Raises the ml_inference gateway errors unchanged.

    `extra_questions` are other questions about the same state. The model answers them in the same request. An
    extra question with the id of the severity question is left out. Without `timeout_seconds` the request has the
    decision client's own time limit.
    """
    questions = {_SEVERITY_QUESTION_ID: _SEVERITY_QUESTION}
    for question_id, question in (extra_questions or {}).items():
        questions.setdefault(question_id, question)
    return ml_inference.decide_when_available(
        DecisionRequest(
            team_id=team_id,
            state=state,
            questions=questions,
            model=SEVERITY_INFERENCE_MODEL,
            privacy_mode=True,
        ),
        timeout_seconds=timeout_seconds,
    )


def read_severity(team_id: int, result: DecisionResult) -> ChoiceAnswer | None:
    """The severity in the result of `ask_severity`, or None when its answer names no severity."""
    answer = result.answers.get(_SEVERITY_QUESTION_ID)
    if not isinstance(answer, ChoiceAnswer) or answer.choice not in ErrorTrackingIssue.Severity.values:
        logger.warning("error_tracking_severity_inference_unexpected_answer", team_id=team_id, answer=repr(answer))
        return None
    return answer


@frozen
class InferredSeverityWrite:
    inferred_severity: str
    stored_severity: str | None

    @property
    def applied(self) -> bool:
        return self.stored_severity == self.inferred_severity


def apply_inferred_severity(
    team_id: int, issue_id: UUID | str, *, expected: str | None, inferred: str
) -> InferredSeverityWrite:
    """Set a model-inferred severity unless the severity changed after ingestion set `expected`."""
    if expected != inferred:
        with transaction.atomic():
            # The conditional update keeps a severity that a person or a rule set while the model ran.
            updated = ErrorTrackingIssue.objects.filter(team_id=team_id, id=issue_id, severity=expected).update(
                severity=inferred, state_updated_at=timezone.now()
            )
            if updated:
                _log_inferred_severity(team_id, issue_id, expected=expected, inferred=inferred)

    write = InferredSeverityWrite(
        inferred_severity=inferred,
        stored_severity=ErrorTrackingIssue.objects.filter(team_id=team_id, id=issue_id)
        .values_list("severity", flat=True)
        .first(),
    )
    if write.applied:
        # Sync even when this call wrote nothing: a retry after a failed sync finds the severity
        # already stored, and the sync is idempotent.
        sync_issues_to_clickhouse(issue_ids=[issue_id], team_id=team_id)
    return write


def _log_inferred_severity(team_id: int, issue_id: UUID | str, *, expected: str | None, inferred: str) -> None:
    issue = ErrorTrackingIssue.objects.select_related("team").get(team_id=team_id, id=issue_id)
    log_activity(
        organization_id=issue.team.organization_id,
        team_id=team_id,
        user=None,
        was_impersonated=False,
        item_id=str(issue.id),
        scope="ErrorTrackingIssue",
        activity="updated",
        strict=True,
        detail=Detail(
            name=issue.name,
            changes=[
                Change(type="ErrorTrackingIssue", field="severity", before=expected, after=inferred, action="changed")
            ],
        ),
    )
