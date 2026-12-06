from collections.abc import Sequence
from urllib.parse import quote

from django.db.models import QuerySet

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
METRIC_CHECKS_URL = "/data-catalog/metrics/{name}?tab=data-quality"
METRICS_URL = "/data-catalog?tab=metrics"
FAMILY = "data_quality"
HIGHLIGHT_KEY = "data_quality_failing"
OWNER_RELEVANCE = 1.0
TEAM_RELEVANCE = 0.6
ONE_DETAIL = "Review it in Data quality"
MANY_DETAIL = "Review them in Data quality"
CATALOG_DETAIL = "Review them in the data catalog"
ONE_FAILING_TITLE = "Data quality check on ‘{subject}’ is failing"
MANY_FAILING_TITLE = "{count} data quality checks are failing"
ONE_WARNING_TITLE = "Data quality check on ‘{subject}’ has a warning"
MANY_WARNINGS_TITLE = "{count} data quality checks have warnings"
ONE_MORE_WARNING = "1 more has a warning."
MORE_WARNINGS = "{count} more have warnings."
ERROR_IMPORTANCE = 0.7
WARNING_IMPORTANCE = 0.35


@frozen
class ViewerChecks:
    checks: tuple[DataQualityCheck, ...]
    opens_data_quality: bool


NO_CHECKS = ViewerChecks(checks=(), opens_data_quality=False)
HIGHLIGHT_FIELDS = (
    "id",
    "severity",
    "owner_id",
    "created_by_id",
    "name",
    "subject_name",
    "subject_type",
    "table_id",
    "saved_query_id",
    "metric_id",
    "posthog_table",
    "check_type",
    "config",
)


def find_failing_checks(context: HighlightContext) -> HighlightFindings:
    if not _failing_checks(context.team.id).exists():
        return HighlightFindings()
    viewer = context.guard(VISIBILITY_GUARD, lambda: _visible_to_viewer(context), NO_CHECKS)
    if not viewer.checks:
        return HighlightFindings()
    return HighlightFindings(items=(_candidate(context, viewer.checks, viewer.opens_data_quality),))


def _failing_checks(team_id: int) -> QuerySet[DataQualityCheck]:
    checks = DataQualityCheck.objects.for_team(team_id).filter(
        deleted=False, enabled=True, last_status=CheckRunStatus.FAILED
    )
    return live_subject_checks(checks).exclude(subject_status=SubjectStatus.ORPHANED)


def _visible_to_viewer(context: HighlightContext) -> ViewerChecks:
    subject = Subject(user_id=context.user.pk)
    with authorization.authorization_session():
        if not can_access(context.team, subject, ResourceType.QUERY, Action.VIEW):
            return NO_CHECKS
        allowed = authorized_subject_types(context.team, subject, context.scopes)
        opens_data_quality = can_access(context.team, subject, ResourceType.WAREHOUSE_OBJECTS, Action.VIEW)
        linkable = allowed if opens_data_quality else allowed & {SubjectType.METRIC}
        if not linkable:
            return NO_CHECKS
        checks = list(_failing_checks(context.team.id).filter(subject_type__in=linkable).only(*HIGHLIGHT_FIELDS))
        if allowed == frozenset(SubjectType) and not can_be_object_denied(context.team, subject):
            return ViewerChecks(checks=tuple(checks), opens_data_quality=opens_data_quality)
        denial = restrict_subject_types(caller_denial_context(context.team, context.user), allowed)
        return ViewerChecks(
            checks=tuple(visible_checks(context.team.id, checks, denial)), opens_data_quality=opens_data_quality
        )


def _destination(checks: Sequence[DataQualityCheck], opens_data_quality: bool) -> str:
    if opens_data_quality:
        return FAILING_CHECKS_URL
    metric_names = {check.subject_name for check in checks}
    if len(metric_names) == 1:
        return METRIC_CHECKS_URL.format(name=quote(metric_names.pop(), safe=""))
    return METRICS_URL


def _candidate(
    context: HighlightContext, checks: Sequence[DataQualityCheck], opens_data_quality: bool
) -> HighlightCandidate:
    errors = [check for check in checks if check.severity == CheckSeverity.ERROR]
    warnings = [check for check in checks if check.severity == CheckSeverity.WARN]
    url = _destination(checks, opens_data_quality)
    owns_one = any((check.owner_id or check.created_by_id) == context.user.id for check in checks)
    return HighlightCandidate(
        key=HIGHLIGHT_KEY,
        label=HighlightLabel.RISK,
        family=FAMILY,
        importance=ERROR_IMPORTANCE if errors else WARNING_IMPORTANCE,
        relevance=OWNER_RELEVANCE if owns_one else TEAM_RELEVANCE,
        title=(
            _count_title(errors, ONE_FAILING_TITLE, MANY_FAILING_TITLE)
            if errors
            else _count_title(warnings, ONE_WARNING_TITLE, MANY_WARNINGS_TITLE)
        ),
        detail=_detail(checks, errors, warnings, url),
        url=url,
    )


def _count_title(checks: Sequence[DataQualityCheck], one: str, many: str) -> str:
    return one.format(subject=short(checks[0].subject_name)) if len(checks) == 1 else many.format(count=len(checks))


def _detail(
    checks: Sequence[DataQualityCheck],
    errors: Sequence[DataQualityCheck],
    warnings: Sequence[DataQualityCheck],
    url: str,
) -> str:
    review = CATALOG_DETAIL if url == METRICS_URL else ONE_DETAIL if len(checks) == 1 else MANY_DETAIL
    if not errors or not warnings:
        return review
    more = ONE_MORE_WARNING if len(warnings) == 1 else MORE_WARNINGS.format(count=len(warnings))
    return f"{more} {review}"
