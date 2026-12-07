from collections.abc import Collection, Iterable, Iterator, Mapping
from typing import Any
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet

from posthog.ingress.contracts import WebhookDelivery
from posthog.models import OrganizationMembership, Team, User

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.workflows.backend.facade.contracts import (
    CohortDependentWorkflow,
    EmailDomainCheck,
    EmailDomainDnsRecord,
    EmailDomainVerification,
    EmailSendingSuspensionChange,
    FlowUtmUpdate,
    MessagingFailure,
    RecentWorkflow,
    ReportOutcome,
    SendCalendarBatchJob,
    TeamUtmDefaults,
    TierDecision,
    TwilioAccount,
    TwilioPhoneNumber,
    WorkflowAccessDenied,
    WorkflowAction,
    WorkflowActivitySummary,
    WorkflowArchived,
    WorkflowListQuery,
    WorkflowNotFound,
    WorkflowSummary,
    WorkflowTaskDailyLimits,
    WorkflowViewAccess,
    WorkflowVisionScanDailyLimits,
)
from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models import HogFlow, TeamWorkflowsConfig
from products.workflows.backend.models.hog_flow.hog_flow import (
    MESSAGING_ACTION_TYPES,
    SANDBOX_EMAIL_ACTION_TYPE,
    opt_out_category_ids,
    static_cohort_ids,
)
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.services import (
    email_utm_defaults,
    messaging_failure_notices,
    step_results,
    workflow_viewers,
)
from products.workflows.backend.services.batch_jobs import create_batch_job
from products.workflows.backend.services.default_email_sender import (
    clear_default_email_sender,
    pick_default_email_sender,
    set_default_email_sender_if_unset,
)
from products.workflows.backend.services.email_sending_controls import (
    ensure_workflows_config,
    get_email_sending_state,
    set_email_sending_tier,
)
from products.workflows.backend.services.existing_email_tools import (
    lookup_existing_email_tools as _lookup_existing_email_tools,
    lookup_existing_email_tools_when_answered as _lookup_existing_email_tools_when_answered,
)
from products.workflows.backend.services.integration_usage import get_active_hog_flows_using_integration
from products.workflows.backend.services.owned_workflow_health import list_owned_workflow_health
from products.workflows.backend.services.template_input_usage import (
    filter_hog_flow_references_by_access_level,
    get_hog_flows_referencing_template_input_keys,
)
from products.workflows.backend.utils.email_sending_tiers import (
    MIN_EMAIL_SENDING_TIER,
    get_email_sending_tier_limits,
    is_tier_enforced,
    max_email_sending_tier,
    resolve_team_email_sending_tier,
)
from products.workflows.backend.utils.rrule_utils import compute_next_occurrences, validate_rrule

__all__ = [
    "WorkflowAccessDenied",
    "WorkflowArchived",
    "WorkflowNotFound",
    "MIN_EMAIL_SENDING_TIER",
    "clear_default_email_sender",
    "compute_next_occurrences",
    "create_batch_job",
    "ensure_workflows_config",
    "filter_hog_flow_references_by_access_level",
    "get_email_sending_state",
    "get_email_sending_tier_limits",
    "get_enforced_email_sending_daily_cap",
    "get_viewable_workflow_ids",
    "get_workflow_access_levels",
    "get_workflow_view_access",
    "get_hog_flows_referencing_template_input_keys",
    "list_owned_workflow_health",
    "max_email_sending_tier",
    "pick_default_email_sender",
    "set_default_email_sender_if_unset",
    "set_email_sending_tier",
    "suspend_email_sending",
    "unsuspend_email_sending",
    "validate_rrule",
]


def search_workflows(
    *,
    project_id: int,
    query: str | None,
    access_control: UserAccessControl,
    limit: int,
    offset: int = 0,
    include_archived: bool = False,
    with_access_levels: bool = False,
    include_count: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Ranked full-text search over a project's workflows, in the result shape of core search.

    ``with_access_levels`` adds ``user_access_level``, the user's resolved level for each workflow.
    ``include_count=False`` skips the count query and reports a total of 0.
    """
    from products.workflows.backend.services import hog_flow_reads  # noqa: PLC0415

    with authorization.authorization_session():
        authorization.reuse_current_rules(access_control)
        return hog_flow_reads.search_workflows(
            project_id=project_id,
            query=query,
            access_control=access_control,
            limit=limit,
            offset=offset,
            include_archived=include_archived,
            with_access_levels=with_access_levels,
            include_count=include_count,
        )


def get_workflow_owner_id(*, team_id: int, workflow_id: UUID) -> int | None:
    try:
        return HogFlow.objects.values_list("created_by_id", flat=True).get(team_id=team_id, id=workflow_id)
    except HogFlow.DoesNotExist:
        raise WorkflowNotFound() from None


def get_workflow_static_cohort_ids(*, team_id: int, workflow_id: UUID) -> set[int]:
    try:
        actions = HogFlow.objects.values_list("actions", flat=True).get(team_id=team_id, id=workflow_id)
    except HogFlow.DoesNotExist:
        raise WorkflowNotFound() from None
    return static_cohort_ids(actions)


def get_workflow_opt_out_category_ids(*, team_id: int, workflow_id: UUID) -> set[str]:
    try:
        actions = HogFlow.objects.values_list("actions", flat=True).get(team_id=team_id, id=workflow_id)
    except HogFlow.DoesNotExist:
        raise WorkflowNotFound() from None
    return opt_out_category_ids(actions)


def can_edit_workflows(*, team_id: int, user_id: int | None, workflow_id: UUID | None = None) -> bool:
    """Whether the user is active, still in the team's organization, and may edit its workflows."""
    if workflow_id is None:
        return _can_access(team_id, user_id, Resource(type=ResourceType.HOG_FLOW, project_id=team_id), Action.EDIT)
    return _can_access_workflow(team_id, user_id, workflow_id, Action.EDIT)


def can_view_workflow(*, team_id: int, user_id: int, workflow_id: UUID) -> bool:
    return _can_access_workflow(team_id, user_id, workflow_id, Action.VIEW)


def _can_access_workflow(team_id: int, user_id: int | None, workflow_id: UUID, action: Action) -> bool:
    flow = HogFlow.objects.filter(team_id=team_id, pk=workflow_id).only("created_by_id").first()
    if flow is None:
        return False
    resource = Resource(
        type=ResourceType.HOG_FLOW, project_id=team_id, id=str(flow.pk), created_by_id=flow.created_by_id
    )
    return _can_access(team_id, user_id, resource, action)


def can_edit_media(*, team_id: int, user_id: int | None) -> bool:
    """Whether the user is active, still in the team's organization, and may add to its media library."""
    return _can_access(team_id, user_id, Resource(type=ResourceType.UPLOADED_MEDIA, project_id=team_id), Action.EDIT)


def _can_access(team_id: int, user_id: int | None, resource: Resource, action: Action) -> bool:
    user = User.objects.filter(id=user_id, is_active=True).first() if user_id else None
    team = Team.objects.get(id=team_id)
    # Access rules alone don't say whether the person is still in the organization.
    if (
        user is None
        or not OrganizationMembership.objects.filter(organization_id=team.organization_id, user=user).exists()
    ):
        return False
    subject = Subject(user_id=user.pk)
    return all(
        authorization.check(
            [
                CheckRequest(resource=Resource.project(team.pk), action=Action.VIEW, subject=subject),
                CheckRequest(resource=resource, action=action, subject=subject),
            ]
        )
    )


def users_who_can_view_workflow(
    *, team: Team, workflow_id: str, created_by_id: int | None, users: Collection[User]
) -> list[User]:
    """The `users` that the workflow detail route lets view this workflow."""
    return workflow_viewers.users_who_can_view_workflow(team, workflow_id, created_by_id, users)


def enable_step_results(*, team_id: int, workflow_id: UUID, owner_id: int) -> None:
    if can_edit_workflows(team_id=team_id, user_id=owner_id, workflow_id=workflow_id):
        step_results.enable_step_results(team_id=team_id, workflow_id=workflow_id)


def workflow_exists(*, team_id: int, workflow_id: UUID) -> bool:
    return HogFlow.objects.filter(team_id=team_id, id=workflow_id).exists()


def get_workflow_task_daily_limits(*, team_id: int) -> WorkflowTaskDailyLimits:
    config = (
        TeamWorkflowsConfig.objects.filter(team_id=team_id)
        .only("workflow_task_rate_limit_per_day", "workflow_task_team_rate_limit_per_day")
        .first()
    )
    if config is None:
        return WorkflowTaskDailyLimits(per_workflow=None, per_team=None)
    return WorkflowTaskDailyLimits(
        per_workflow=config.workflow_task_rate_limit_per_day,
        per_team=config.workflow_task_team_rate_limit_per_day,
    )


def get_workflow_vision_scan_daily_limits(*, team_id: int) -> WorkflowVisionScanDailyLimits:
    config = (
        TeamWorkflowsConfig.objects.filter(team_id=team_id)
        .only("replay_vision_scan_rate_limit_per_day", "replay_vision_scan_team_rate_limit_per_day")
        .first()
    )
    if config is None:
        return WorkflowVisionScanDailyLimits(per_workflow=None, per_team=None)
    return WorkflowVisionScanDailyLimits(
        per_workflow=config.replay_vision_scan_rate_limit_per_day,
        per_team=config.replay_vision_scan_team_rate_limit_per_day,
    )


def is_email_workflow_run_link_tag_enabled(*, team_id: int) -> bool:
    # `Team.workflows_config` creates the settings row when it is missing, so a read-only caller uses this instead.
    enabled = (
        TeamWorkflowsConfig.objects.filter(team_id=team_id)
        .values_list("email_workflow_run_link_tag_enabled", flat=True)
        .first()
    )
    if enabled is None:
        return TeamWorkflowsConfig._meta.get_field("email_workflow_run_link_tag_enabled").default
    return enabled


def accept_github_event(delivery: WebhookDelivery) -> None:
    """The inbound GitHub App webhook enters workflows here, so its consumer needs no internal import."""
    # Deferred to keep the Kafka producer off the facade import path.
    from products.workflows.backend.github_workflow_events import emit_github_event  # noqa: PLC0415

    emit_github_event(delivery.event_type, dict(delivery.payload), delivery.delivery_id or "")


def accept_ses_event(delivery: WebhookDelivery) -> None:
    """The inbound SES events SNS topic enters workflows here, so its consumer needs no internal import."""
    # Deferred to keep the Celery task and the SNS callback client off the facade import path.
    from products.workflows.backend.services.ses_tenant_events import handle_ses_tenant_event  # noqa: PLC0415

    handle_ses_tenant_event(delivery)


def get_workflow_names(*, team_id: int, workflow_ids: Iterable[str]) -> dict[str, str]:
    """Names keyed by the workflow id as a string. Deleted workflows are left out."""
    return {
        str(pk): (name or "")
        for pk, name in HogFlow.objects.filter(team_id=team_id, id__in=list(workflow_ids)).values_list("id", "name")
    }


def _team_workflows(team_id: int, workflow_ids: Iterable[str] | None) -> QuerySet[HogFlow]:
    queryset = HogFlow.objects.filter(team_id=team_id)
    return queryset if workflow_ids is None else queryset.filter(id__in=list(workflow_ids))


def get_viewable_workflow_ids(
    *,
    team_id: int,
    user_id: int,
    workflow_ids: Iterable[str] | None = None,
    tag_name: str | None = None,
) -> set[str]:
    """The ids, as strings, of the team's workflows the reader may view."""
    from products.workflows.backend.services import hog_flow_reads  # noqa: PLC0415

    return hog_flow_reads.get_viewable_workflow_ids(
        team_id=team_id, subject=Subject(user_id=user_id), workflow_ids=workflow_ids, tag_name=tag_name
    )


def get_workflow_access_levels(
    *, team_id: int, user_access_control: UserAccessControl, workflow_ids: Collection[str]
) -> Mapping[str, str | None]:
    """The reader's effective access level for each of the team's workflows, keyed by the workflow id as a string."""
    rows = HogFlow.objects.filter(team_id=team_id, id__in=list(workflow_ids)).values_list("id", "created_by_id")
    from products.workflows.backend.services import hog_flow_reads  # noqa: PLC0415

    return hog_flow_reads.workflow_access_levels(
        team_id, [(str(pk), creator) for pk, creator in rows], user_access_control
    )


def get_workflow_view_access(
    *, team_id: int, subject: Subject | None = None, workflow_ids: Iterable[str] | None = None
) -> WorkflowViewAccess:
    """What the reader may view, for records that outlive their workflow. A denial outlives the workflow it names, so a
    deleted workflow stays hidden from a reader denied it, and otherwise follows their access to workflows as a whole."""
    resource = Resource(type=ResourceType.HOG_FLOW, project_id=team_id)
    with authorization.authorization_session():
        view = authorization.list_objects(resource=resource, action=Action.VIEW, subject=subject, creator_exempt=True)
        historical = authorization.list_objects(resource=resource, action=Action.QUERY, subject=subject)
    existing = {
        str(pk): creator for pk, creator in _team_workflows(team_id, workflow_ids).values_list("id", "created_by_id")
    }
    viewable = {pk for pk, creator in existing.items() if view.allows(pk, created_by_user_id=creator)}
    can_view_deleted = historical.complete and historical.excluded
    denied = historical.ids if can_view_deleted else frozenset()
    return WorkflowViewAccess(
        viewable_ids=frozenset(viewable),
        blocked_ids=(frozenset(existing) | denied) - viewable,
        can_view_deleted=can_view_deleted,
    )


def get_workflow_summary(*, team_id: int, workflow_id: str) -> WorkflowSummary:
    row = (
        HogFlow.objects.filter(team_id=team_id, id=workflow_id).values("id", "name", "status", "trigger__type").first()
    )
    if row is None:
        raise WorkflowNotFound()
    return WorkflowSummary(
        id=str(row["id"]), name=row["name"] or "", status=row["status"], trigger_type=row["trigger__type"]
    )


def get_workflow_actions(*, team_id: int, workflow_id: str) -> list[WorkflowAction]:
    row = HogFlow.objects.filter(team_id=team_id, id=workflow_id).values("actions").first()
    if row is None:
        raise WorkflowNotFound()
    return [
        WorkflowAction(
            id=str(a.get("id", "")),
            kind=str(a.get("type", "")),
            name=str(a.get("name") or a.get("type") or ""),
            description=str(a["description"]) if a.get("description") else None,
        )
        for a in (row["actions"] or [])
        if isinstance(a, dict)
    ]


def get_workflow_summaries(*, team_id: int, workflow_ids: Iterable[str]) -> list[WorkflowSummary]:
    return [
        WorkflowSummary(id=str(row["id"]), name=row["name"] or "", status=row["status"])
        for row in _team_workflows(team_id, workflow_ids).values("id", "name", "status")
    ]


def get_workflow_batch_job_ids(*, team_id: int, workflow_id: str) -> list[str]:
    """The ids, as strings, of every batch job (broadcast send) of one workflow."""
    return [
        str(pk)
        for pk in HogFlowBatchJob.objects.filter(team_id=team_id, hog_flow_id=workflow_id).values_list("id", flat=True)
    ]


def get_batch_job_workflow_ids(*, team_id: int, batch_job_ids: Iterable[str]) -> dict[str, str]:
    """The workflow id of each of the team's batch jobs, both as strings. Unknown ids are left out."""
    return {
        str(pk): str(hog_flow_id)
        for pk, hog_flow_id in HogFlowBatchJob.objects.filter(team_id=team_id, id__in=list(batch_job_ids)).values_list(
            "id", "hog_flow_id"
        )
    }


def get_recent_batch_jobs(
    *, team_id: int, workflow_ids: Iterable[str], limit: int
) -> dict[str, list[SendCalendarBatchJob]]:
    queries = [
        HogFlowBatchJob.objects.filter(team_id=team_id, hog_flow_id=workflow_id)
        .order_by("-created_at")
        .values("id", "hog_flow_id", "status", "created_at")[:limit]
        for workflow_id in dict.fromkeys(workflow_ids)
    ]
    if not queries:
        return {}
    rows = queries[0].union(*queries[1:], all=True) if len(queries) > 1 else queries[0]
    jobs: dict[str, list[SendCalendarBatchJob]] = {}
    for row in sorted(rows, key=lambda item: item["created_at"], reverse=True):
        jobs.setdefault(str(row["hog_flow_id"]), []).append(
            SendCalendarBatchJob(id=row["id"], status=row["status"], created_at=row["created_at"])
        )
    return jobs


def search_broadcast_summaries(
    *, team_id: int, search: str, user_access_control: UserAccessControl, limit: int
) -> list[WorkflowSummary]:
    from products.workflows.backend.services.hog_flow_reads import list_workflow_summaries  # noqa: PLC0415

    return list_workflow_summaries(
        team_id=team_id,
        query=WorkflowListQuery(broadcast_eligible=True),
        user_access_control=user_access_control,
        limit=limit,
        name_contains=search,
    )


def has_active_workflows(*, team_id: int) -> bool:
    active = HogFlow.objects.filter(team_id=team_id, status=HogFlow.State.ACTIVE)
    sends_own_messages = Q()
    for action_type in MESSAGING_ACTION_TYPES:
        if action_type != SANDBOX_EMAIL_ACTION_TYPE:
            sends_own_messages |= Q(actions__contains=[{"type": action_type}])
    return active.filter(~Q(actions__contains=[{"type": SANDBOX_EMAIL_ACTION_TYPE}]) | sends_own_messages).exists()


def has_active_workflow_for_warehouse_table(*, team_id: int, trigger_source: str, table_name: str) -> bool:
    return HogFlow.objects.filter(
        team_id=team_id,
        status=HogFlow.State.ACTIVE,
        trigger__type=trigger_source,
        trigger__table_name=table_name,
    ).exists()


def active_workflow_warehouse_table_names(
    *, team_id: int, trigger_source: str, table_names: Collection[str]
) -> set[str]:
    """The given warehouse table names that an active workflow triggers on."""
    return set(
        HogFlow.objects.filter(
            team_id=team_id,
            status=HogFlow.State.ACTIVE,
            trigger__type=trigger_source,
            trigger__table_name__in=list(table_names),
        ).values_list("trigger__table_name", flat=True)
    )


def get_workflow_activity_summary(*, team_id: int, recent_limit: int) -> WorkflowActivitySummary:
    """Total and non-archived workflow counts, plus the most recently updated workflows."""
    qs = HogFlow.objects.filter(team_id=team_id)
    recent = qs.order_by("-updated_at")[:recent_limit].values("id", "name", "status", "updated_at")
    return WorkflowActivitySummary(
        total_count=qs.count(),
        active_count=qs.exclude(status=HogFlow.State.ARCHIVED).count(),
        recent=tuple(
            RecentWorkflow(
                id=str(row["id"]), name=row["name"] or "", status=row["status"], updated_at=row["updated_at"]
            )
            for row in recent
        ),
    )


def get_active_workflows_using_integration(*, team_id: int, integration_id: int) -> list[WorkflowSummary]:
    return [
        WorkflowSummary(id=str(flow.id), name=flow.name or "", status=flow.status)
        for flow in get_active_hog_flows_using_integration(team_id=team_id, integration_id=integration_id)
    ]


def get_active_workflows_using_realtime_cohort(
    *, team_id: int, cohort_ids: Collection[int]
) -> list[CohortDependentWorkflow]:
    # Deferred to keep the cdp filter compiler, and the HogQL schema it loads, off the django.setup() path.
    from products.workflows.backend.services.cohort_usage import (  # noqa: PLC0415
        get_active_hog_flows_using_realtime_cohort,
    )

    return [
        CohortDependentWorkflow(id=str(flow.id), name=flow.name or "", status=flow.status)
        for flow in get_active_hog_flows_using_realtime_cohort(team_id=team_id, cohort_ids=cohort_ids)
    ]


def team_has_active_workflows_using_cohorts(*, team_id: int) -> bool:
    """Cheap pre-check: False means no active workflow in the team can rely on any cohort."""
    # Deferred for the same reason as get_active_workflows_using_realtime_cohort.
    from products.workflows.backend.services.cohort_usage import (  # noqa: PLC0415
        team_has_active_hog_flows_mentioning_cohorts,
    )

    return team_has_active_hog_flows_mentioning_cohorts(team_id)


def get_enforced_email_sending_daily_cap(team_id: int) -> int | None:
    """The team's daily email cap from its trust tier, 0 while tiers are not enforced, or None when the lookup failed."""
    if not is_tier_enforced():
        return 0
    resolved = resolve_team_email_sending_tier(team_id)
    return resolved.limits.per_day if resolved.enforced else None


def recompute_email_sending_tier(
    team_id: int, *, user_id: int | None = None, was_impersonated: bool = False
) -> TierDecision | None:
    # Deferred to keep the ClickHouse metrics client off the facade import path.
    from products.workflows.backend.services.email_sending_tier import (  # noqa: PLC0415
        recompute_email_sending_tier_for_team,
    )

    return recompute_email_sending_tier_for_team(team_id, user_id=user_id, was_impersonated=was_impersonated)


def suspend_email_sending(
    team_id: int, reason: str, *, user_id: int | None = None, was_impersonated: bool = False
) -> EmailSendingSuspensionChange:
    """Suspends the team's workflow email, writes the audit row, and tells the team by email and in the app."""
    # Deferred because the facade loads while Django loads models, and the email tasks need the models loaded.
    from products.workflows.backend.services import email_sending_suspension  # noqa: PLC0415

    return email_sending_suspension.suspend_email_sending(
        team_id, reason, user_id=user_id, was_impersonated=was_impersonated
    )


def unsuspend_email_sending(
    team_id: int, *, user_id: int | None = None, was_impersonated: bool = False
) -> EmailSendingSuspensionChange:
    """Re-enables the team's workflow email, writes the audit row, and tells the team by email and in the app."""
    # Deferred for the same reason as suspend_email_sending.
    from products.workflows.backend.services import email_sending_suspension  # noqa: PLC0415

    return email_sending_suspension.unsuspend_email_sending(team_id, user_id=user_id, was_impersonated=was_impersonated)


# The provider helpers look the provider class up on the providers package at call time, which
# also keeps boto3 and the Twilio client off the facade import path.


def create_ses_email_domain(
    domain: str,
    *,
    mail_from_subdomain: str,
    team_id: int,
    org_team_ids: Iterable[int] | None = None,
    unverified_claimant_team_ids: Iterable[int] = (),
    keep_existing_mail_from: bool = False,
) -> None:
    from products.workflows.backend import providers  # noqa: PLC0415
    from products.workflows.backend.tasks.ses_tenant_state import sync_ses_tenant_state_task  # noqa: PLC0415

    providers.SESProvider().create_email_domain(
        domain,
        mail_from_subdomain=mail_from_subdomain,
        team_id=team_id,
        org_team_ids=org_team_ids,
        unverified_claimant_team_ids=unverified_claimant_team_ids,
        keep_existing_mail_from=keep_existing_mail_from,
    )
    # AWS sends no event for a new tenant, and a trusted account's floor waits on the first sync.
    transaction.on_commit(lambda: sync_ses_tenant_state_task.delay(team_id), robust=True)


def get_ses_mail_from_subdomain(domain: str) -> str | None:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.SESProvider().get_mail_from_subdomain(domain)


def update_ses_mail_from_subdomain(domain: str, *, mail_from_subdomain: str) -> None:
    from products.workflows.backend import providers  # noqa: PLC0415

    providers.SESProvider().update_mail_from_subdomain(domain, mail_from_subdomain=mail_from_subdomain)


def verify_ses_email_domain(domain: str, *, mail_from_subdomain: str, team_id: int) -> EmailDomainVerification:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.SESProvider().verify_email_domain(
        domain, mail_from_subdomain=mail_from_subdomain, team_id=team_id, keep_existing_mail_from=True
    )


def get_ses_email_domain_status(domain: str, *, mail_from_subdomain: str, team_id: int) -> EmailDomainCheck:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.SESProvider().get_email_domain_status(
        domain, mail_from_subdomain=mail_from_subdomain, team_id=team_id
    )


def email_domain_check_with_organization_proof(check: EmailDomainCheck, *, domain: str, token: str) -> EmailDomainCheck:
    """The check, with the record that proves this organization owns a domain another organization also claims."""
    from products.workflows.backend.services.email_domain_proof import with_organization_proof  # noqa: PLC0415

    return with_organization_proof(check, domain=domain, token=token)


def email_domain_organization_proof_published(domain: str, *, token: str) -> bool:
    from products.workflows.backend.services.email_domain_proof import organization_proof_published  # noqa: PLC0415

    return organization_proof_published(domain, token)


def email_domain_organization_proof_record(domain: str, *, token: str) -> EmailDomainDnsRecord:
    from products.workflows.backend.services.email_domain_proof import organization_proof_record  # noqa: PLC0415

    record = organization_proof_record(domain, token)
    return {
        "type": "verification",
        "recordType": "TXT",
        "recordHostname": record.hostname,
        "recordValue": record.value,
        "status": "pending",
    }


def remove_ses_tenant_associations(domain: str, *, team_ids: Iterable[int]) -> None:
    from products.workflows.backend import providers  # noqa: PLC0415

    providers.SESProvider().remove_tenant_associations(domain, team_ids=team_ids)


def get_maildev_email_domain_status(domain: str, *, mail_from_subdomain: str) -> EmailDomainCheck:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.maildev_email_domain_status(domain, mail_from_subdomain=mail_from_subdomain)


def lookup_existing_email_tools(root_domain: str) -> list[str]:
    return _lookup_existing_email_tools(root_domain)


def lookup_existing_email_tools_when_answered(root_domain: str) -> list[str] | None:
    return _lookup_existing_email_tools_when_answered(root_domain)


def delete_ses_identity(identity: str) -> None:
    from products.workflows.backend import providers  # noqa: PLC0415

    providers.SESProvider().delete_identity(identity)


def list_ses_bounce_suppressions() -> Iterator[list[str]]:
    """Yield the addresses on the SES account-level suppression list for a bounce, one page at a time."""
    from products.workflows.backend import providers  # noqa: PLC0415

    yield from providers.SESProvider().list_bounce_suppressions()


def get_maildev_mock_dns_records() -> list[EmailDomainDnsRecord]:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.MAILDEV_MOCK_DNS_RECORDS


def get_twilio_phone_numbers(*, account_sid: str, auth_token: str) -> list[TwilioPhoneNumber]:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.TwilioProvider(account_sid=account_sid, auth_token=auth_token).get_phone_numbers()


def get_twilio_account_info(*, account_sid: str, auth_token: str) -> TwilioAccount:
    from products.workflows.backend import providers  # noqa: PLC0415

    return providers.TwilioProvider(account_sid=account_sid, auth_token=auth_token).get_account_info()


def load_team_utm_defaults(team_id: int) -> TeamUtmDefaults:
    return email_utm_defaults.load_team_utm_defaults(team_id)


def flow_ids_with_active_schedule(team_id: int) -> set[UUID]:
    return email_utm_defaults.flow_ids_with_active_schedule(team_id)


def seed_new_email_steps_with_utm_defaults(
    actions: list[dict[str, Any]], existing_action_ids: Iterable[str], defaults: TeamUtmDefaults
) -> None:
    email_utm_defaults.seed_new_email_actions(actions, existing_action_ids, defaults)


def release_edited_email_utm_keys(
    actions: list[dict[str, Any]],
    stored_actions: list[Any],
    stored_draft: dict[str, Any] | None,
    defaults: TeamUtmDefaults,
    *,
    saving_draft: bool,
) -> None:
    email_utm_defaults.release_edited_keys(actions, stored_actions, stored_draft, defaults, saving_draft=saving_draft)


def is_utm_apply_eligible(flow: HogFlow, has_active_schedule: bool) -> bool:
    return email_utm_defaults.is_apply_eligible(flow, has_active_schedule)


def plan_flow_utm_update(
    actions: list[Any], draft: dict[str, Any] | None, defaults: TeamUtmDefaults, enable_where_off: bool
) -> FlowUtmUpdate | None:
    return email_utm_defaults.plan_flow_update(actions, draft, defaults, enable_where_off)


def messaging_failure_notices_enabled(team: Team, *, only_evaluate_locally: bool = False) -> bool:
    return messaging_failure_notices.notices_enabled(team, only_evaluate_locally=only_evaluate_locally)


def report_messaging_failure(failure: MessagingFailure) -> ReportOutcome:
    return messaging_failure_notices.report_failure(failure)


def report_messaging_recovered(team_id: int, kind: MessagingFailureKind, resource_id: str) -> None:
    messaging_failure_notices.report_recovered(team_id, kind, resource_id)
