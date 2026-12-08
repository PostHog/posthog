"""Execute one check and record the result.

Never called in-request: every path into here comes from a Temporal activity, because a check runs
an arbitrary warehouse query and there is no response worth waiting for.

A check that cannot be compiled or executed is recorded as ``errored``, not raised. One broken
check must not take down the rest of its suite.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum, auto
from typing import Any

from django.db import transaction

from opentelemetry import trace

from posthog.schema import HogQLQueryResponse

from posthog.hogql.context import HogQLContext
from posthog.hogql.database.database import Database
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.query import execute_hogql_query, names_a_missing_column

from posthog.clickhouse.query_tagging import Feature, Product, tags_context
from posthog.exceptions_capture import capture_exception
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.user import User

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.security.backend.facade.api import access_refused as security_access_refused
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

from ..facade.enums import CheckRunStatus, SubjectStatus, SubjectType, SuiteRunTrigger
from ..models import DataQualityCheck, DataQualitySuiteRun
from .compiler import compile_check, related_subject_ref
from .contracts import CompiledCheck, Evaluation, SubjectRef
from .registry import get_spec
from .run_records import record_check_run
from .staged_audit import StagedSubjectOverride, build_staged_database, replayable_failing_rows_query
from .subject_access import check_type_reads_beyond_subject, pin_referenced_subjects
from .subjects import reads_only_the_subject, resolve_subject
from .types.common import within_bounds

QUERY_TYPE = "data_quality_check"

FAILING_STATUSES = (CheckRunStatus.FAILED, CheckRunStatus.ERRORED)

STAGED_FILES_UNREADABLE = "The staged files could not be read, so this data was not audited."

MAX_CACHED_DATABASES = 4

AUTOMATED_RUN_CALL_SITE = "data_quality_automated_run"

NO_PERSON_TO_RUN_AS = (
    "This check needs a person with access to this project to run it, and none is recorded. "
    "Run it yourself, or edit its definition to become its author."
)

tracer = trace.get_tracer(__name__)


class _ReferenceState(Enum):
    NOT_SUPPLIED = auto()


@dataclass(frozen=True)
class CheckOutcome:
    """What one check execution produced, before it is written down."""

    status: CheckRunStatus
    failed_row_count: int | None = None
    observed_value: float | None = None
    compiled_query: str = ""
    error: str = ""
    referenced_subjects: list[dict[str, str]] | None | _ReferenceState = _ReferenceState.NOT_SUPPLIED
    audited_staged_refresh: bool = False
    unauthorized: bool = False


@tracer.start_as_current_span("data_quality.run_check")
def run_check(
    check: DataQualityCheck,
    suite_run: DataQualitySuiteRun,
    team: Team,
    staged: StagedSubjectOverride | None = None,
    database_cache: "dict[Any, Database | None] | None" = None,
) -> CheckOutcome:
    """Compile, execute, and persist one check. Updates the check's denormalized status.

    Runs under an explicit team scope because there is no request context out here, and saving a
    check reads its own previous state through the fail-closed manager to build the activity log.
    ``staged`` redirects the subject's table at unpublished files for write-audit-publish runs (see
    logic/staged_audit); the cache is shared across a batch so each ACL posture builds one database.
    """
    span = trace.get_current_span()
    span.set_attribute("data_quality.check_type", check.check_type)
    span.set_attribute("data_quality.subject_type", check.subject_type)
    started_at = datetime.now(UTC)
    monotonic_start = time.monotonic()

    try:
        outcome = _execute(check, suite_run, team, staged, database_cache)
    except Exception as err:
        outcome = CheckOutcome(status=CheckRunStatus.ERRORED, error=str(err))
    outcome = replace(outcome, audited_staged_refresh=staged is not None)

    duration_ms = int((time.monotonic() - monotonic_start) * 1000)
    finished_at = datetime.now(UTC)
    with team_scope(team.id):
        _record_run(check, suite_run, outcome, started_at, finished_at, duration_ms)
        _update_check(check, outcome, finished_at)
    return outcome


def record_unrunnable_check(
    check: DataQualityCheck,
    suite_run: DataQualitySuiteRun,
    team: Team,
    reason: str,
    audited_staged_refresh: bool = False,
) -> CheckOutcome:
    """A check with no run row reads, in the health state and the API, exactly like one that passed."""
    outcome = CheckOutcome(status=CheckRunStatus.ERRORED, error=reason, audited_staged_refresh=audited_staged_refresh)
    finished_at = datetime.now(UTC)
    with team_scope(team.id):
        _record_run(check, suite_run, outcome, finished_at, finished_at, duration_ms=0)
        _update_check(check, outcome, finished_at)
    return outcome


@dataclass(frozen=True)
class _Authorization:
    """How one run's query executes against warehouse access control."""

    run_as: User | None
    bypass: bool


SERVICE_AUTHORIZATION = _Authorization(run_as=None, bypass=True)


def _authorize(
    check: DataQualityCheck,
    suite_run: DataQualitySuiteRun,
    team: Team,
    reads_only_its_subject: Callable[[], bool],
) -> _Authorization | None:
    """How a run's query must execute so HogQL enforces the right warehouse access control.

    A check that reads beyond its declared subject -- ``custom_sql`` runs arbitrary HogQL,
    ``relationships`` also reads its target subject -- can otherwise be used to read a failing-row
    count over a table the caller was denied. The defense is to run the query as a user whose
    warehouse ACL HogQL will apply, so a denied object errors the check instead of leaking.

    - Manual runs execute as their initiator.
    - Automated runs (materialization, source sync) have no initiator. A check constrained to only
      its declared subject exposes nothing the definition doesn't already name, so the service
      bypass is safe. A check that reads a further subject has no such guarantee, so it executes as
      whoever last authored the definition, since they were authorized against what it now reads.
      With no author, or an author who can no longer query the project, returning ``None`` errors
      the run rather than bypassing the ACL.
    """
    if suite_run.trigger == SuiteRunTrigger.MANUAL:
        if suite_run.created_by is None and _needs_a_principal(check, reads_only_its_subject):
            return None
        return _Authorization(run_as=suite_run.created_by, bypass=suite_run.created_by is None)
    if not _needs_a_principal(check, reads_only_its_subject):
        return SERVICE_AUTHORIZATION
    author = check.definition_author
    if author is None or not _can_still_query_the_project(author, team):
        return None
    return _Authorization(run_as=author, bypass=False)


def _can_still_query_the_project(author: User, team: Team) -> bool:
    if not author.is_active:
        return False
    if team.organization.is_active is False or team.organization.is_pending_deletion:
        return False
    if OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(author, team.organization):
        return False
    if _an_access_rule_blocks(author, team):
        return False
    subject = Subject(user_id=author.id)
    return all(
        authorization.check(
            [
                CheckRequest(resource=Resource.project(team.id), action=Action.VIEW, subject=subject),
                CheckRequest(
                    resource=Resource(type=ResourceType.QUERY, project_id=team.id), action=Action.VIEW, subject=subject
                ),
            ]
        )
    )


def _an_access_rule_blocks(author: User, team: Team) -> bool:
    return security_access_refused(
        SecuritySubject(
            email=author.email,
            user_uuid=str(author.uuid),
            organization_ids=(str(team.organization_id),),
            ip=None,
        ),
        SecuritySurface.APP,
        call_site=AUTOMATED_RUN_CALL_SITE,
        enforce=True,
    )


def _needs_a_principal(check: DataQualityCheck, reads_only_its_subject: Callable[[], bool]) -> bool:
    """Whether the run must execute as a user rather than under the service bypass."""
    return (
        check_type_reads_beyond_subject(check.check_type)
        or check.subject_type == SubjectType.POSTHOG_TABLE
        or not reads_only_its_subject()
    )


def _reads_only_its_subject(
    check: DataQualityCheck, subject: SubjectRef, team: Team, service_database: "Database | None"
) -> bool:
    if service_database is None:
        return False
    column_name = check.column_name if get_spec(check.check_type).requires_column else ""
    return reads_only_the_subject(service_database, team.pk, subject, column_name)


def _database(
    team: Team,
    staged: StagedSubjectOverride | None,
    authorization: _Authorization,
    cache: "dict[Any, Database | None] | None",
) -> "Database | None":
    """The database for this run's ACL posture, built once per posture per batch."""
    key = _cache_key(authorization)
    if cache is not None and key in cache:
        cache[key] = cache.pop(key)
        return cache[key]
    database = _build_database(team, staged, authorization)
    if cache is not None:
        if len(cache) >= MAX_CACHED_DATABASES:
            cache.pop(next(iter(cache)))
        cache[key] = database
    return database


def _cache_key(authorization: _Authorization) -> Any:
    return authorization.run_as.id if authorization.run_as is not None else "__bypass__"


def _is_cached(authorization: _Authorization, cache: "dict[Any, Database | None] | None") -> bool:
    return cache is not None and _cache_key(authorization) in cache


def _build_database(
    team: Team, staged: StagedSubjectOverride | None, authorization: _Authorization
) -> "Database | None":
    if staged is not None:
        return build_staged_database(
            team,
            staged.saved_query_id,
            staged.queryable_folder,
            user=authorization.run_as,
            bypass_warehouse_access_control=authorization.bypass,
        )
    return Database.create_for(
        team=team,
        user=authorization.run_as,
        modifiers=create_default_modifiers_for_team(team),
        bypass_warehouse_access_control=authorization.bypass,
    )


def staged_subject_is_reachable(
    team: Team,
    staged: StagedSubjectOverride,
    cache: "dict[Any, Database | None] | None" = None,
) -> bool:
    """Whether the staged files can be repointed at all, before any check runs.

    Independent of which user a check executes as, so a batch settles it once. Shares the runner's
    cache, so the database built here is the one the service-bypass runs reuse.
    """
    return _database(team, staged, SERVICE_AUTHORIZATION, cache) is not None


def _execute(
    check: DataQualityCheck,
    suite_run: DataQualitySuiteRun,
    team: Team,
    staged: StagedSubjectOverride | None = None,
    database_cache: "dict[Any, Database | None] | None" = None,
) -> CheckOutcome:
    # A hard-deleted subject nulls the FK; there is no id left to resolve.
    if check.subject_uuid is None:
        check.subject_status = SubjectStatus.ORPHANED
        return CheckOutcome(status=CheckRunStatus.SKIPPED, error="The subject was deleted.")

    subject = resolve_subject(team.id, check.subject_type, check.subject_uuid)
    if not subject.exists:
        check.subject_status = SubjectStatus.ORPHANED
        return CheckOutcome(status=CheckRunStatus.SKIPPED, error="The subject no longer resolves.")

    check.subject_status = SubjectStatus.ACTIVE
    check.subject_name = subject.name

    authorization = _authorize(
        check,
        suite_run,
        team,
        lambda: _reads_only_its_subject(
            check, subject, team, _database(team, staged, SERVICE_AUTHORIZATION, database_cache)
        ),
    )
    if authorization is None:
        return CheckOutcome(
            status=CheckRunStatus.ERRORED,
            error=NO_PERSON_TO_RUN_AS,
            unauthorized=True,
        )

    related = related_subject_ref(check.check_type, check.config)
    compiled = compile_check(
        check_type=check.check_type,
        subject=subject,
        column_name=check.column_name,
        config=check.config,
        related_subject=resolve_subject(team.id, *related) if related else None,
    )
    if staged is not None and subject.subject_type == SubjectType.METRIC:
        return CheckOutcome(status=CheckRunStatus.ERRORED, error="Metric checks cannot audit staged data.")
    if staged is not None:
        compiled = _replayable_against_sources(compiled, team, staged)
    referenced_subjects = pin_referenced_subjects(team.id, check.check_type, check.config, subject=subject)
    try:
        outcome = _execute_compiled(check, subject, compiled, team, authorization, staged, database_cache)
    except Exception as err:
        outcome = CheckOutcome(
            status=CheckRunStatus.ERRORED,
            error=str(err),
            compiled_query=compiled.printed_failing_rows_query,
            unauthorized=isinstance(err, TableAccessDeniedError),
        )
    return replace(outcome, referenced_subjects=referenced_subjects)


def _replayable_against_sources(compiled: CompiledCheck, team: Team, staged: StagedSubjectOverride) -> CompiledCheck:
    try:
        replayable = replayable_failing_rows_query(team.pk, staged.saved_query_id, compiled.failing_rows)
    except Exception as err:
        capture_exception(err)
        replayable = None
    return replace(compiled, printed_failing_rows_query=replayable or "")


def _execute_compiled(
    check: DataQualityCheck,
    subject: SubjectRef,
    compiled: CompiledCheck,
    team: Team,
    authorization: _Authorization,
    staged: StagedSubjectOverride | None,
    database_cache: "dict[Any, Database | None] | None",
) -> CheckOutcome:
    reused = _is_cached(authorization, database_cache)
    database = _database(team, staged, authorization, database_cache)
    if database is None:
        # Falling back to the unmodified database would read the live view and rule on data the
        # publish would not write, so a staged run that cannot repoint errors instead.
        return CheckOutcome(status=CheckRunStatus.ERRORED, error=STAGED_FILES_UNREADABLE)

    try:
        response = _query(check, subject, compiled, team, authorization, staged, database)
    except Exception as err:
        if not reused or database_cache is None or not names_a_missing_column(err):
            raise
        database_cache.pop(_cache_key(authorization), None)
        fresh = _database(team, staged, authorization, database_cache)
        if fresh is None or (authorization.bypass and not _reads_only_its_subject(check, subject, team, fresh)):
            raise
        response = _query(check, subject, compiled, team, authorization, staged, fresh)
    return _interpret(compiled, check.config, response.results, response.columns or [])


def _query(
    check: DataQualityCheck,
    subject: SubjectRef,
    compiled: CompiledCheck,
    team: Team,
    authorization: _Authorization,
    staged: StagedSubjectOverride | None,
    database: Database,
) -> HogQLQueryResponse:
    with tags_context(
        product=Product.DATA_QUALITY,
        feature=Feature.DATA_QUALITY_CHECK,
        data_quality_check_id=str(check.id),
        data_quality_check_type=check.check_type,
        data_quality_subject_type=subject.subject_type,
        data_quality_subject_id=subject.subject_uuid,
    ):
        # The query runs as the user whose warehouse ACL HogQL should enforce (see _authorize). The
        # service-level bypass is only used where there is no actor and the query is constrained to
        # the check's declared subject, so it can't reach a warehouse object the definition doesn't
        # already name.
        modifiers = create_default_modifiers_for_team(team)
        context = HogQLContext(
            team_id=team.pk,
            user=authorization.run_as,
            database=database,
            modifiers=modifiers,
            bypass_warehouse_access_control=authorization.bypass,
        )
        return execute_hogql_query(
            query=compiled.query,
            team=team,
            query_type=QUERY_TYPE,
            user=authorization.run_as,
            modifiers=modifiers,
            bypass_warehouse_access_control=authorization.bypass,
            refresh_stale_view_columns=staged is None,
            context=context,
        )


def _interpret(
    compiled: CompiledCheck,
    config: dict[str, Any],
    results: list[Any] | None,
    columns: list[str],
) -> CheckOutcome:
    if not results:
        return CheckOutcome(
            status=CheckRunStatus.ERRORED,
            compiled_query=compiled.printed_failing_rows_query,
            error="The check query returned no rows.",
        )

    row = dict(zip(columns, results[0]))
    observed = _as_float(row.get("observed_value"))

    if compiled.evaluation is Evaluation.BOUNDS:
        status = (
            CheckRunStatus.PASSED
            if within_bounds(observed, config.get("min"), config.get("max"))
            else CheckRunStatus.FAILED
        )
        failed_row_count = None
    else:
        failed_row_count = int(row.get("failure_count") or 0)
        status = CheckRunStatus.PASSED if failed_row_count == 0 else CheckRunStatus.FAILED

    return CheckOutcome(
        status=status,
        failed_row_count=failed_row_count,
        observed_value=observed,
        compiled_query=compiled.printed_failing_rows_query,
    )


def _as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _record_run(
    check: DataQualityCheck,
    suite_run: DataQualitySuiteRun,
    outcome: CheckOutcome,
    started_at: datetime,
    finished_at: datetime,
    duration_ms: int,
) -> None:
    if check.subject_uuid is None:
        return
    record_check_run(
        check.team_id,
        quality_check=check,
        suite_run=suite_run,
        subject_type=check.subject_type,
        subject_uuid=check.subject_uuid,
        subject_name=check.subject_name,
        check_type=check.check_type,
        check_fingerprint=check.fingerprint,
        column_name=check.column_name,
        check_config=check.config,
        check_severity=check.severity,
        referenced_subjects=(
            outcome.referenced_subjects
            if outcome.referenced_subjects is not _ReferenceState.NOT_SUPPLIED
            else pin_referenced_subjects(
                check.team_id,
                check.check_type,
                check.config,
                subject=resolve_subject(check.team_id, check.subject_type, check.subject_uuid),
            )
        ),
        status=outcome.status,
        failed_row_count=outcome.failed_row_count,
        observed_value=outcome.observed_value,
        compiled_query=outcome.compiled_query,
        audited_staged_refresh=outcome.audited_staged_refresh,
        error=outcome.error,
        duration_ms=duration_ms,
        started_at=started_at,
        finished_at=finished_at,
    )


def _update_check(check: DataQualityCheck, outcome: CheckOutcome, finished_at: datetime) -> None:
    """Stamps the check with the instant its run row carries, so failing_since matches the opening run's finished_at."""
    check.last_status = outcome.status
    check.last_run_at = finished_at
    updated = ["last_status", "last_run_at", "subject_name", "subject_status", "updated_at"]
    if outcome.status is CheckRunStatus.PASSED:
        check.last_succeeded_at = finished_at
        # Written only by the run that earned it. A failing run holds whatever this row said when its
        # batch loaded it, so listing the column unconditionally would let it overwrite a success a
        # concurrent run committed in between.
        updated.append("last_succeeded_at")
    if outcome.status not in FAILING_STATUSES:
        # Any run that did not fail ends the streak: a pass clears it, and a skipped run (its subject
        # deleted or unresolved) is not a failure to measure from. Cleared unconditionally, unlike the
        # guarded claim below, because only a failing run holds whatever this row said when its batch
        # loaded it -- so only it must defer to the conditional update rather than overwrite a state a
        # concurrent run committed in between.
        check.failing_since = None
        updated.append("failing_since")
    # One transaction, so the row lock the status write takes is held across the streak claim. Apart,
    # the two commit separately and a concurrent pass can land in the gap: the claim then matches
    # failing_since IS NULL and stamps a streak onto a row that already reads passed.
    with transaction.atomic():
        check.save(update_fields=updated)
        if outcome.status in FAILING_STATUSES:
            _claim_failing_streak(check, finished_at)


def _claim_failing_streak(check: DataQualityCheck, failed_at: datetime) -> None:
    claimed = (
        DataQualityCheck.objects.for_team(check.team_id)
        .filter(id=check.id, failing_since__isnull=True)
        .update(failing_since=failed_at)
    )
    if claimed:
        check.failing_since = failed_at
        return
    check.refresh_from_db(fields=["failing_since"])
