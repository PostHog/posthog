from collections.abc import Sequence

from posthog.dataclasses import frozen

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.highlights.backend.facade.api import short
from products.highlights.backend.facade.contracts import HighlightCandidate, HighlightContext, HighlightFindings
from products.highlights.backend.facade.enums import HighlightLabel

from .facade.enums import CheckRunStatus, CheckSeverity, SubjectStatus, SubjectType
from .logic.access import can_access
from .logic.checks import live_subject_checks
from .logic.permissions import authorized_subject_types, restrict_subject_types
from .logic.subject_access import caller_denial_context, can_be_object_denied, visible_checks
from .models import DataQualityCheck

SOURCE_NAME = "data_quality_failing_checks"
VISIBILITY_GUARD = f"{SOURCE_NAME}.visible"
FAILING_CHECKS_URL = "/models?tab=data-quality&status=failing"
FAMILY = "data_quality"
OWNER_RELEVANCE = 1.0
TEAM_RELEVANCE = 0.6
ONE_DETAIL = "Review it in Data quality"
MANY_DETAIL = "Review them in Data quality"


@frozen
class SeverityRow:
    importance: float
    one_title: str
    many_title: str


SEVERITY_ROWS: dict[CheckSeverity, SeverityRow] = {
    CheckSeverity.ERROR: SeverityRow(
        importance=0.7,
        one_title="Data quality check on ‘{subject}’ is failing",
        many_title="{count} data quality checks are failing",
    ),
    CheckSeverity.WARN: SeverityRow(
        importance=0.35,
        one_title="Data quality check on ‘{subject}’ has a warning",
        many_title="{count} data quality checks have warnings",
    ),
}


def find_failing_checks(context: HighlightContext) -> HighlightFindings:
    failing = _failing_checks(context.team.id)
    if not failing:
        return HighlightFindings()
    visible: list[DataQualityCheck] = context.guard(VISIBILITY_GUARD, lambda: _visible_to_viewer(context, failing), [])
    return HighlightFindings(
        items=tuple(
            _candidate(context, severity, row, checks)
            for severity, row in SEVERITY_ROWS.items()
            if (checks := [check for check in visible if check.severity == severity])
        )
    )


def _failing_checks(team_id: int) -> list[DataQualityCheck]:
    checks = DataQualityCheck.objects.for_team(team_id).filter(
        deleted=False, enabled=True, last_status=CheckRunStatus.FAILED
    )
    return list(live_subject_checks(checks).exclude(subject_status=SubjectStatus.ORPHANED))


def _visible_to_viewer(context: HighlightContext, checks: list[DataQualityCheck]) -> list[DataQualityCheck]:
    subject = Subject(user_id=context.user.pk)
    with authorization.authorization_session():
        if not can_access(context.team, subject, ResourceType.QUERY, Action.VIEW):
            return []
        allowed = authorized_subject_types(context.team, subject, context.scopes)
        if not allowed:
            return []
        if allowed == frozenset(SubjectType) and not can_be_object_denied(context.team, subject):
            return checks
        denial = restrict_subject_types(caller_denial_context(context.team, context.user), allowed)
        return visible_checks(context.team.id, checks, denial)


def _candidate(
    context: HighlightContext, severity: CheckSeverity, row: SeverityRow, checks: Sequence[DataQualityCheck]
) -> HighlightCandidate:
    owns_one = any((check.owner_id or check.created_by_id) == context.user.id for check in checks)
    return HighlightCandidate(
        key=f"data_quality_failing:{severity}",
        label=HighlightLabel.RISK,
        family=FAMILY,
        importance=row.importance,
        relevance=OWNER_RELEVANCE if owns_one else TEAM_RELEVANCE,
        title=(
            row.one_title.format(subject=short(checks[0].subject_name))
            if len(checks) == 1
            else row.many_title.format(count=len(checks))
        ),
        detail=ONE_DETAIL if len(checks) == 1 else MANY_DETAIL,
        url=FAILING_CHECKS_URL,
    )
