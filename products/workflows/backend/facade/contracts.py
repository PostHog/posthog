import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, Protocol, TypedDict
from uuid import UUID

from posthog.dataclasses import frozen

from products.workflows.backend.facade.enums import (
    EmailDomainSetupRecordKind,
    EmailDomainSetupRecordStatus,
    EmailDomainSetupRecordType,
    EmailDomainSetupStatus,
    EmailDomainSetupStepKey,
    EmailDomainSetupStepState,
    EmailDraftFallbackReason,
    EmailDraftOrigin,
    HogFlowBatchJobState,
    HogFlowScheduleStatus,
    HogFlowTemplateExitCondition,
    HogFlowTemplateScope,
    InboundEmailContentStatus,
    InboundEmailDomainKind,
    InboundEmailDomainStatus,
    PushTokenImportRowFailureReason,
    PushTokenImportStatus,
    ReceivedEmailStatus,
    SetupStepKey,
    TeamMemberSlackDmOutcome,
    WorkflowImportNoteLevel,
    WorkflowProposalStatus,
)

if TYPE_CHECKING:
    from posthog.models.team.team import Team
    from posthog.models.user import User


@frozen
class WorkflowViewAccess:
    viewable_ids: frozenset[str]
    blocked_ids: frozenset[str]
    can_view_deleted: bool

    def allows(self, workflow_id: str) -> bool:
        if workflow_id in self.viewable_ids:
            return True
        return self.can_view_deleted and bool(workflow_id) and workflow_id not in self.blocked_ids


@frozen
class WorkflowSummary:
    id: str
    name: str
    status: str


@frozen
class CohortDependentWorkflow:
    id: str
    name: str
    status: str


@frozen
class RecentWorkflow:
    id: str
    name: str
    status: str
    updated_at: datetime | None


@frozen
class WorkflowActivitySummary:
    total_count: int
    active_count: int
    recent: tuple[RecentWorkflow, ...]


@frozen
class OwnedWorkflowHealth:
    """A live workflow one person created: its runs over the last 7 days and what waits on its owner."""

    workflow_id: UUID
    name: str
    succeeded: int
    failed: int
    email_sending_paused: bool
    pending_suggestions: int


@frozen
class UnusableEmailSender:
    """A sender an email step names that cannot send: it exists with an unverified domain, or it can't be found.

    `sender_id` is None when the step's id is one the send path cannot load, such as a number stored as text.
    """

    sender_id: str | None
    unverified: bool


@frozen
class UnusableEmailStep:
    """An email step that cannot send all its emails. `senders` is empty when the step names no sender at all."""

    id: str
    name: str
    senders: tuple[UnusableEmailSender, ...]

    @property
    def has_no_sender(self) -> bool:
        return not self.senders


@frozen
class WorkflowWithUnusableSenders:
    """A live workflow with email steps that cannot send all their emails."""

    id: str
    name: str
    created_by_id: int | None
    steps: tuple[UnusableEmailStep, ...]

    @property
    def sender_ids(self) -> list[str | None]:
        ids = {sender.sender_id for step in self.steps for sender in step.senders}
        return sorted(ids, key=lambda sender_id: (sender_id is None, sender_id or ""))

    @property
    def has_step_without_sender(self) -> bool:
        return any(step.has_no_sender for step in self.steps)


@frozen
class WorkflowTaskDailyLimits:
    """A team's daily caps on tasks created by workflows. None means the default cap applies."""

    per_workflow: int | None
    per_team: int | None


@frozen
class WorkflowVisionScanDailyLimits:
    """A team's daily caps on Replay Vision scans requested by workflows. None means the default cap applies."""

    per_workflow: int | None
    per_team: int | None


@frozen
class RealtimeAudienceCohort:
    """A realtime cohort a batch audience sends to from the realtime pipeline's membership."""

    id: int
    name: str
    ready: bool
    # False when the realtime pipeline doesn't run for the cohort's project, so it never becomes ready.
    can_finish: bool


@frozen
class WorkflowBatchJob:
    """One batch run of a workflow.

    ``created_by`` carries the core ``User`` row rather than a projection of it, so the
    presentation layer keeps serializing it through core's ``UserBasicSerializer`` and the
    generated ``UserBasic`` component stays as it was.
    """

    id: UUID
    hog_flow_id: UUID
    status: HogFlowBatchJobState
    filters: dict[str, Any]
    variables: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    created_by: "User | None"


class WorkflowBatchJobNotFound(Exception):
    pass


@frozen
class WorkflowSchedule:
    """One recurring schedule of a workflow."""

    id: UUID
    hog_flow_id: UUID
    rrule: str
    starts_at: datetime
    timezone: str
    variables: dict[str, Any]
    status: HogFlowScheduleStatus
    next_run_at: datetime | None
    created_at: datetime
    updated_at: datetime


@frozen
class SendCalendarBatchJob:
    """One batch run, with only the fields the send calendar shows."""

    id: UUID
    status: HogFlowBatchJobState
    created_at: datetime


@frozen
class SendCalendarFlow:
    """An active, scheduled email workflow, with only the fields a send calendar card shows.

    The email fields come from the first email step. ``audience_properties`` and ``audience_type``
    come from a batch trigger's filters, and ``email_to`` only from a schedule trigger, which has no
    audience. ``batch_jobs`` holds only the runs inside the requested range.
    """

    id: UUID
    name: str | None
    origin_product: str | None
    created_by: "User | None"
    user_access_level: str | None
    trigger_type: str
    audience_properties: list[dict[str, Any]]
    audience_type: str | None
    email_to: str | None
    message_category_id: str | None
    schedules: tuple[WorkflowSchedule, ...]
    batch_jobs: tuple[SendCalendarBatchJob, ...]


class WorkflowScheduleNotFound(Exception):
    pass


@frozen
class ProcessedSchedules:
    """The schedule ids one scheduler pass fired, initialized, or failed on."""

    processed: list[str]
    initialized: list[str]
    failed: list[str]


@frozen
class WorkflowReplayTarget:
    """What staff tooling needs to decide whether a workflow's failed runs can be replayed."""

    id: str
    team_id: int
    name: str
    status: str
    # Templates of the workflow's function steps, so template filters can match a workflow.
    template_ids: tuple[str, ...]
    # The rerun worker skips runs of these workflows, because their message data was not stored. Push counts too.
    sends_sensitive_email: bool


@dataclass(frozen=True)
class HogFlowReference:
    id: str
    name: str
    status: str


@frozen
class AccountAudienceCustomPropertyFilter:
    """One custom-property predicate of a batch audience (key = definition id)."""

    definition_id: UUID
    operator: str
    value: Any = None


AccountAssignmentStatus = Literal["all", "assigned", "unassigned"]

SuggestionsScoutRunReason = Literal[
    "first_run",
    "backstop",
    "opted_in",
    "published",
    "suggestion_resolved",
    "sends_matured",
    "conversions_settled",
]


@frozen
class AccountAudienceFilters:
    """Account selection for a batch run; empty filters mean every account with an external_id."""

    tag_names: tuple[str, ...] = ()
    assignment_status: AccountAssignmentStatus | None = None
    assigned_to_user_ids: tuple[int, ...] = ()
    all_roles_unassigned: bool = False
    custom_properties: tuple[AccountAudienceCustomPropertyFilter, ...] = ()


class AccountAudienceProvider(Protocol):
    def count_accounts(self, team: "Team", filters: AccountAudienceFilters) -> int: ...

    def list_account_external_ids(
        self, team: "Team", filters: AccountAudienceFilters, *, cursor: str | None, limit: int
    ) -> list[str]: ...

    def get_account_group_type_name(self, team: "Team") -> str | None: ...


@frozen
class RealtimeCohortStatus:
    """How far a realtime cohort audience is from having its membership calculated."""

    id: int
    name: str
    # A CohortRealtimeState value: "ready", "building", "rebuilding" or "needs_attention".
    state: str
    percent_complete: int | None


@frozen
class RateLimitedAudienceAllowance:
    """How far a sending rate limit can raise an email batch audience above its tier's cap."""

    # The fastest rate that qualifies. A faster rate keeps the tier's cap.
    max_emails_per_hour: int
    max_days: int
    # The audience a send at max_emails_per_hour reaches in max_days.
    limit: int


@frozen
class AudienceSize:
    """How many recipients a batch audience matches, and the most a batch trigger may send to."""

    affected: int
    total: int
    limit: int
    dedupe_key: str | None
    # Set when the audience is one realtime cohort. A send waits until that cohort is ready.
    realtime_cohort: RealtimeCohortStatus | None = None
    # Set when a realtime cohort shares the audience with other conditions, which a save rejects.
    realtime_cohort_with_other_conditions: RealtimeAudienceCohort | None = None
    # Set when a sending rate limit can raise this audience's limit. None when no rate can.
    rate_limited: RateLimitedAudienceAllowance | None = None
    # Keys of the project's test account filters the audience leaves out because they only apply to events.
    skipped_test_account_filters: list[str] = field(default_factory=list)


@frozen
class AudiencePage:
    """One cursor-paginated page of a batch audience: person, group or account ids."""

    ids: list[str]
    has_more: bool


class PeopleImportInvalid(Exception):
    """The upload cannot be used. The message is shown to the person who sent it."""


@frozen
class PeopleImportSummary:
    """What an uploaded people list kept, and how many rows it dropped and why."""

    cohort_id: int
    row_count: int
    new_people: int
    columns: list[str]
    dropped_invalid_email: int
    dropped_duplicate_email: int
    dropped_too_large: int
    # Rows no person matched, left out because the import doesn't create new people.
    skipped_new_people: int = 0
    # How the people that rows matched by email spell that email in PostHog.
    person_emails: tuple[str, ...] = ()


@frozen
class ProviderContactsResult:
    """What importing one provider list of contacts did. Notes say what to fix when it failed."""

    status: Literal["created", "skipped", "failed"]
    cohort_id: int | None = None
    cohort_name: str = ""
    # Contacts sent to become or update a person. Ingestion adds them to the cohort a few minutes later.
    people: int = 0
    new_people: int = 0
    skipped_new_people: int = 0
    # Contacts without a valid email address, or repeating an earlier one.
    dropped: int = 0
    notes: tuple[str, ...] = ()
    # How the people the contacts matched spell their email in PostHog, which can differ from the provider's.
    person_emails: tuple[str, ...] = ()
    # Where the people wait to be sent, in `chunks` parts, for `import_contact_chunk` and `fill_contacts_cohort`.
    storage_prefix: str = ""
    chunks: int = 0


class ContactsCaptureFailed(Exception):
    """Capture didn't acknowledge every event of a part. Sending the part again is safe."""

    def __init__(self, message: str, *, acknowledged: int = 0, new_people: int = 0) -> None:
        super().__init__(message)
        # The part's people whose events capture did take, and how many of them are new.
        self.acknowledged = acknowledged
        self.new_people = new_people


class ContactsImportAccessLost(Exception):
    """The person who started the import can't edit persons in the project anymore. Another try finds the same."""


class ContactsCohortGone(Exception):
    """The cohort a list fills was deleted or isn't static anymore. Another try finds the same."""


class ContactsPartMissing(Exception):
    """A stored part of a contact list can't be read, so nothing may treat the list as complete."""


class ContactsCleanupFailed(Exception):
    """Object storage kept some of the parts an import stored."""


@frozen
class ContactChunkOutcome:
    """What sending one stored part of a provider list did."""

    people: int
    # Of them, the people PostHog had once ingestion caught up.
    found: int
    # Of them, the people PostHog didn't have when the list was stored.
    new_people: int = 0


@frozen
class ContactsCohortFilled:
    """How a provider list's cohort changed once every part was in."""

    members: int
    # Members not on the list anymore, such as contacts who left it or unsubscribed.
    removed: int


@frozen
class EmailSendingTierLimits:
    """What a trust tier allows: a daily send cap and a maximum batch audience."""

    tier: int
    per_day: int
    max_batch_audience: int


@frozen
class TierDecision:
    team_id: int
    previous_tier: int
    new_tier: int
    reason: str

    @property
    def changed(self) -> bool:
        return self.previous_tier != self.new_tier


@frozen
class EmailSendingState:
    """A team's email sending controls. A team with no config row reads as the field defaults."""

    suspended_at: datetime | None
    suspension_reason: str
    tier: int
    tier_pinned: bool
    tier_updated_at: datetime | None
    provider_paused: bool = False
    provider_reputation_impact: str = ""


@frozen
class EmailSendingSuspensionChange:
    """The outcome of a suspend or unsuspend request.

    ``changed_at`` is set only when this request flipped the state. ``previously_suspended_at`` is
    set when a suspend request found the team already suspended. ``notification_failed`` is set when
    the state flipped but the email or the in-app notification to the team could not be sent.
    """

    changed_at: datetime | None
    previously_suspended_at: datetime | None = None
    notification_failed: bool = False


@frozen
class EmailInfrastructureHealth:
    """How the email every project in this region sends through PostHog fared, rounded for display."""

    emails_sent_at_least: int
    bounce_rate: float
    complaint_rate: float


@frozen
class EmailSendingNextTier:
    """What a project needs to do for the daily check to move it up one tier."""

    emails_per_day: int
    daily_target: int
    days_required: int
    days_reached: int
    # The tier check does not promote a project before this, however much it sends.
    not_before: datetime


@frozen
class EmailSendingRecentRates:
    """The short window the daily check demotes on, next to the limits it holds the rates to."""

    window_days: int
    emails_sent: int
    bounce_rate: float
    complaint_rate: float
    complaints: int
    max_bounce_rate: float
    max_complaint_rate: float
    # The daily check's verdicts on these numbers, which also apply its minimum-volume rules.
    bounces_within_limits: bool
    complaints_within_limits: bool


@frozen
class EmailSendingAllowanceChange:
    changed_at: datetime
    previous_emails_per_day: int
    emails_per_day: int
    # The tier decision reason the change was logged with, or staff_set for a hand-set tier.
    reason: str


@frozen
class EmailSendingAllowance:
    """A project's sending tier, what it allows, and how much of that it has used."""

    tier: int
    max_tier: int
    emails_per_day: int
    max_batch_audience: int
    emails_sent_last_day: int
    enforced: bool
    # The largest batch a slow enough sending rate limit allows. None when no rate raises the cap.
    rate_limited_max_batch_audience: int | None = None
    # None at the top tier and for a tier staff pinned, which the daily check never moves.
    next_tier: EmailSendingNextTier | None = None
    # None for a tier staff pinned, which the daily check never moves.
    recent_rates: EmailSendingRecentRates | None = None
    # Newest first.
    recent_changes: tuple[EmailSendingAllowanceChange, ...] = ()


class StaffPausedError(Exception):
    """A customer tried to resume a pause only staff may clear."""


# The app metric names the deliverability signals are read from. A Complaint (the recipient's
# "report spam" relayed through the provider's feedback loop) is recorded as `email_blocked`, and
# only permanent bounces count as `email_bounced_hard`, matching how AWS counts its bounce rate.
# See the SES webhook handler in nodejs/src/cdp/services/messaging/helpers/ses.ts.
SENT_METRIC: Final[str] = "email_sent"
HARD_BOUNCE_METRIC: Final[str] = "email_bounced_hard"
COMPLAINT_METRIC: Final[str] = "email_blocked"
EMAIL_HEALTH_METRIC_NAMES: Final[list[str]] = [SENT_METRIC, HARD_BOUNCE_METRIC, COMPLAINT_METRIC]


@frozen
class EmailSendingCounts:
    sent: int = 0
    bounced_hard: int = 0
    complained: int = 0

    def plus(self, counts: Mapping[str, int]) -> "EmailSendingCounts":
        return EmailSendingCounts(
            sent=self.sent + counts.get(SENT_METRIC, 0),
            bounced_hard=self.bounced_hard + counts.get(HARD_BOUNCE_METRIC, 0),
            complained=self.complained + counts.get(COMPLAINT_METRIC, 0),
        )


@frozen
class FlowEmailTotals:
    counts_by_flow: dict[str, EmailSendingCounts]
    names_by_flow_id: dict[str, str]


@frozen
class WorkflowTemplate:
    """A workflow template stored in the database, owned by one team.

    ``created_by`` carries the core ``User`` row rather than a projection of it, so the
    presentation layer keeps serializing it through core's ``UserBasicSerializer``.

    ``edges`` and ``actions`` hold lists, but a row saved without them keeps the model default
    ``{}``, so both fields can also be a dict.
    """

    id: UUID
    team_id: int
    name: str
    description: str
    image_url: str | None
    tags: list[str]
    scope: HogFlowTemplateScope
    created_at: datetime
    created_by: "User | None"
    updated_at: datetime
    trigger: dict[str, Any]
    trigger_masking: dict[str, Any] | None
    conversion: dict[str, Any] | None
    exit_condition: HogFlowTemplateExitCondition
    edges: list[dict[str, Any]] | dict[str, Any]
    actions: list[dict[str, Any]] | dict[str, Any]
    abort_action: str | None
    variables: list[dict[str, Any]] | None


class WorkflowTemplateNotFound(Exception):
    pass


@frozen
class FunctionTemplateSchema:
    """The parts of a cdp function template that a workflow step validates its inputs against."""

    type: str
    inputs_schema: list[dict[str, Any]] | None


# The provider payloads below are TypedDicts, not frozen dataclasses: the email-verify endpoint
# returns them as JSON without a serializer, so the keys are the API response keys.

EmailDomainVerificationStatus = Literal["success", "failed", "pending"]


class EmailDomainDnsRecord(TypedDict):
    """One DNS record the customer adds before the domain can send email."""

    type: Literal["verification", "dkim", "mail_from", "dmarc"]
    recordType: Literal["TXT", "CNAME", "MX"]
    recordHostname: str
    recordValue: str
    status: Literal["success", "pending"]
    priority: NotRequired[int]


class EmailDomainVerification(TypedDict):
    status: EmailDomainVerificationStatus
    dnsRecords: list[EmailDomainDnsRecord]


@frozen
class EmailDomainStatusRecord:
    kind: EmailDomainSetupRecordKind
    hostname: str
    type: EmailDomainSetupRecordType
    value: str
    priority: int | None = None
    status: EmailDomainSetupRecordStatus = EmailDomainSetupRecordStatus.PENDING


@frozen
class EmailDomainStatusStep:
    key: EmailDomainSetupStepKey
    state: EmailDomainSetupStepState


@frozen
class EmailDomainCheck:
    """What the email provider and public DNS report for a sending domain, read without changing either."""

    status: EmailDomainSetupStatus
    steps: tuple[EmailDomainStatusStep, ...]
    records: tuple[EmailDomainStatusRecord, ...]
    every_dns_lookup_answered: bool = True

    @property
    def is_verified(self) -> bool:
        return self.status == EmailDomainSetupStatus.VERIFIED

    # The Django cache pickles what it stores, so the check goes in as a JSON string of plain values.
    def to_json(self) -> str:
        return json.dumps(
            {
                "status": self.status.value,
                "steps": [{"key": step.key.value, "state": step.state.value} for step in self.steps],
                "records": [
                    {
                        "kind": record.kind.value,
                        "hostname": record.hostname,
                        "type": record.type.value,
                        "value": record.value,
                        "priority": record.priority,
                        "status": record.status.value,
                    }
                    for record in self.records
                ],
                "every_dns_lookup_answered": self.every_dns_lookup_answered,
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> "EmailDomainCheck":
        data = json.loads(raw)
        return cls(
            status=EmailDomainSetupStatus(data["status"]),
            steps=tuple(
                EmailDomainStatusStep(
                    key=EmailDomainSetupStepKey(step["key"]), state=EmailDomainSetupStepState(step["state"])
                )
                for step in data["steps"]
            ),
            records=tuple(
                EmailDomainStatusRecord(
                    kind=EmailDomainSetupRecordKind(record["kind"]),
                    hostname=str(record["hostname"]),
                    type=EmailDomainSetupRecordType(record["type"]),
                    value=str(record["value"]),
                    priority=None if record["priority"] is None else int(record["priority"]),
                    status=EmailDomainSetupRecordStatus(record["status"]),
                )
                for record in data["records"]
            ),
            every_dns_lookup_answered=bool(data["every_dns_lookup_answered"]),
        )


class EmailProviderUnavailableError(Exception):
    """The email provider could not be reached or refused the read, so the domain's state is unknown."""


class TwilioCredentialsRejected(Exception):
    """Twilio answered 401: the account SID or auth token is wrong."""


class TwilioPhoneNumber(TypedDict):
    """The fields callers read. The Twilio payload has more keys."""

    sid: str
    phone_number: str
    friendly_name: str


class TwilioAccount(TypedDict, total=False):
    """Empty when the Twilio request fails."""

    sid: str


@frozen
class TeamUtmDefaults:
    enabled: bool
    params: dict[str, str]


@frozen
class FlowUtmUpdate:
    actions: list[dict[str, Any]] | None
    draft_actions: list[dict[str, Any]] | None
    emails_updated: int
    emails_turned_on: int


@frozen
class UtmDefaultsWriteResult:
    write: "WorkflowWriteResult"
    plan: FlowUtmUpdate


@frozen
class MessageAsset:
    invocation_id: str
    action_id: str
    function_id: str
    parent_run_id: str
    kind: str
    distinct_id: str
    person_id: str
    recipient: str
    subject: str
    status: str
    sent_at: datetime
    # Human-readable workflow name; enriched by the endpoint before serialization.
    # Left blank when the workflow no longer exists so the frontend falls back to function_id.
    function_name: str = ""
    in_transactional_email_log: bool | None = None


@frozen
class WorkflowRevisionSummary:
    """One entry of a workflow's version history, without the content snapshot."""

    version: int
    created_at: datetime
    created_by: "User | None"


@frozen
class WorkflowRevision:
    version: int
    created_at: datetime
    created_by: "User | None"
    content: dict[str, Any]


class WorkflowRevisionNotFound(Exception):
    pass


class WorkflowDraftExists(Exception):
    """A draft is staged and the caller did not ask to overwrite it."""


class WorkflowDraftChanged(Exception):
    """The staged draft changed since the caller confirmed the overwrite."""


class WorkflowStale(Exception):
    """The workflow was written elsewhere after the caller loaded the version it edits."""


class WorkflowHasNoDraft(Exception):
    """Publish found no staged draft."""


@frozen
class Workflow:
    """A workflow as the API reads it.

    Each set secret input in ``actions``, ``trigger`` and ``draft`` is already replaced by the
    ``{"secret": True}`` presence marker, so the contract never carries a secret value.
    ``created_by`` carries the core ``User`` row, so the presentation layer keeps serializing it
    through core's ``UserBasicSerializer``. ``user_access_level`` is the reader's access level, or
    None when the reader is a service credential.

    ``edges`` and ``actions`` hold lists, but a row saved without them keeps the model default
    ``{}``, so both fields can also be a dict.
    """

    id: UUID
    team_id: int
    name: str | None
    description: str
    version: int
    status: str
    origin_product: str | None
    created_at: datetime
    created_by: "User | None"
    updated_at: datetime
    trigger: Any
    trigger_masking: dict[str, Any] | None
    conversion: dict[str, Any] | None
    exit_condition: str
    email_sending_rate_limit: dict[str, Any] | None
    edges: list[dict[str, Any]] | dict[str, Any]
    actions: list[dict[str, Any]] | dict[str, Any]
    abort_action: str | None
    variables: list[dict[str, Any]] | None
    billable_action_types: list[str] | None
    schedules: tuple[WorkflowSchedule, ...]
    draft: dict[str, Any] | None
    draft_updated_at: datetime | None
    action_redirects: dict[str, str] | None
    email_sending_paused_at: datetime | None
    email_sending_paused_reason: str
    email_sending_paused_by: str
    email_sending_resumed_at: datetime | None
    user_access_level: str | None
    # Tag names, sorted.
    tags: tuple[str, ...] = ()
    # Read on the list only. A single-workflow read leaves both None and ``schedules`` filled.
    pending_suggestions: int | None = None
    suggestions_enabled: bool | None = None


@frozen
class SuggestionsSample:
    """Whether the live version has sent enough email for the suggestions scout to judge it."""

    reached: bool
    # Tracked sends (sent minus untracked) from the live version's busiest email step in the window.
    tracked_sends: int
    # All sends, tracked or not, from the live version's busiest email step in the window.
    sends: int
    # A readable conversion goal lets untracked sends count toward the floor.
    reads_conversion: bool
    required_sends: int
    version_live_since: datetime


@frozen
class WorkflowRef:
    """A workflow's identity and dispatch settings, for an action that does not return the workflow.

    It carries no step configuration, so it holds no secret input. ``trigger_type`` and
    ``trigger_filters`` come from the stored trigger.
    """

    id: UUID
    team_id: int
    name: str | None
    status: str
    version: int
    trigger_type: str | None
    trigger_filters: dict[str, Any]
    variables: list[dict[str, Any]] | None
    # Read from the published steps, not the draft.
    has_email_step: bool


# Engagement tracking and message assets key on this id, so it stays stable across versions.
TRANSACTIONAL_EMAIL_ACTION_ID: Final[str] = "transactional_email"


@frozen
class TransactionalEmailContent:
    """What a transactional email's workflow sends, taken from the message template it was made from."""

    message_template_id: UUID
    name: str
    subject: str
    preheader: str
    html: str
    text: str
    # None uses the project's default sender on create, and keeps the workflow's sender on update.
    from_integration_id: int | None
    message_category_id: UUID | None
    # Sends keep a placeholder instead of the body, and clicks drop the link's query string.
    sensitive: bool = False
    click_tracking_enabled: bool | None = None
    # Empty values use the sender's own address, name and default reply-to.
    from_email: str = ""
    from_name: str = ""
    reply_to: str = ""


@frozen
class SendingDomainSetup:
    setup_url: str
    unverified_sender_id: int | None


@frozen
class CodeEmailWorkflow:
    """The labels on the hidden workflow behind an email sent from code under a `template_key`."""

    id: UUID
    description: str
    tags: tuple[str, ...]
    sensitive: bool


class TransactionalEmailSenderUnavailable(Exception):
    """No verified email sender: neither the requested one nor the project's default."""


class SandboxSenderUnavailable(Exception):
    pass


class TransactionalEmailSenderRequired(Exception):
    """The project has several verified email senders and no default, so the send has to name one."""


class TransactionalEmailContentInvalid(Exception):
    """The content has no subject or no body, so the workflow could not send it."""


TRANSACTIONAL_PUSH_ACTION_ID: Final[str] = "transactional_push"


@frozen
class TransactionalPushContent:
    """What a transactional push's workflow sends, taken from the message template it was made from."""

    message_template_id: UUID
    name: str
    title: str
    body: str
    # The Firebase and APNs integrations the push goes out through.
    channel_ids: tuple[int, ...]
    message_category_id: UUID | None
    image: str = ""
    link: str = ""
    data: Mapping[str, str] = field(default_factory=dict)
    # Sends keep a placeholder instead of the title and body.
    sensitive: bool = False


class TransactionalPushContentInvalid(Exception):
    """The content has no title or body, or no push channel, so the workflow could not send it."""


class TransactionalPushChannelUnavailable(Exception):
    """A push channel is not a Firebase or APNs integration of this project."""


class WorkflowNotFound(Exception):
    pass


class WorkflowArchived(Exception):
    """An archived workflow cannot be enabled or disabled."""


@frozen
class WorkflowListQuery:
    """What a workflow list asks for. The view validates each value before it builds one.

    ``field_filters`` holds the raw exact-match, ``name`` and ``optimization_enabled`` query parameters. The
    service validates them and raises WorkflowListFiltersInvalid when one does not parse.
    """

    search: str = ""
    created_by_uuid: UUID | None = None
    types: frozenset[str] = frozenset()
    origin_product: str | None = None
    trigger: Any = None
    broadcast_eligible: bool = False
    broadcast_statuses: frozenset[str] = frozenset()
    suggestions_first: bool = False
    # A workflow matches when it carries at least one of these tags.
    tags: frozenset[str] = frozenset()
    latest_send_first: bool = False
    field_filters: Mapping[str, str] = field(default_factory=dict)


@frozen
class WorkflowListFilterError:
    message: str
    code: str | None


class WorkflowListFiltersInvalid(Exception):
    """A field filter did not parse. ``errors`` maps each parameter to its errors."""

    def __init__(self, errors: dict[str, list[WorkflowListFilterError]]) -> None:
        super().__init__(errors)
        self.errors = errors


class WorkflowAccessDenied(Exception):
    """The caller's access level for the workflow is below `required_level`."""

    def __init__(self, required_level: str) -> None:
        super().__init__(required_level)
        self.required_level = required_level


@frozen
class WorkflowEditState:
    """A workflow's stored fields, as the serializer validates an edit against them.

    Unlike ``Workflow``, it carries the encrypted secret inputs: validation recovers a secret the
    editor sent back masked from these maps. Both stay out of ``repr``. Presentation reads it only
    to validate an edit and never returns it.
    """

    id: UUID
    team_id: int
    name: str | None
    status: str
    disabled_from_active: bool
    version: int
    origin_product: str | None
    created_by: "User | None"
    updated_at: datetime
    trigger: Any
    trigger_masking: dict[str, Any] | None
    conversion: dict[str, Any] | None
    exit_condition: str
    email_sending_rate_limit: dict[str, Any] | None
    edges: list[dict[str, Any]] | dict[str, Any]
    actions: list[dict[str, Any]] | dict[str, Any]
    abort_action: str | None
    variables: list[dict[str, Any]] | None
    draft: dict[str, Any] | None
    draft_updated_at: datetime | None
    encrypted_inputs: dict[str, Any] | None = field(default=None, repr=False)
    draft_encrypted_inputs: dict[str, Any] | None = field(default=None, repr=False)


@frozen
class WorkflowActor:
    """Who made a workflow change, for its activity log entry. ``team_id`` is the project the request
    came through. ``user`` carries the core ``User`` row, as ``log_activity`` takes it."""

    organization_id: UUID
    team_id: int
    user: "User | None"
    was_impersonated: bool


@frozen
class WorkflowWriteResult:
    previous: Mapping[str, object]
    current: Mapping[str, object]
    routed_to_draft: bool = False
    schedules_paused: int = 0


class WorkflowProposalNotFound(Exception):
    pass


class WorkflowProposalResolved(Exception):
    """The suggestion was approved or rejected already."""


class WorkflowProposalConflicts(Exception):
    """Someone changed the steps or fields the suggestion is about since it was written."""

    def __init__(self, conflicts: list[str]) -> None:
        super().__init__(conflicts)
        self.conflicts = conflicts


@frozen
class ProposalApproval:
    """The approved suggestion, and the workflow's fields from before and after its draft was staged."""

    proposal: "WorkflowProposalRecord"
    previous: Mapping[str, object]
    current: Mapping[str, object]


@frozen
class ProposalChanges:
    """What approving a suggestion would stage. `conflicts` names the steps or fields someone else
    changed since it was written; approval is refused while there are any."""

    changes: dict
    conflicts: list[str]


@frozen
class WorkflowProposalRecord:
    """A change to a workflow that an agent proposed, and how a human resolved it."""

    id: UUID
    title: str
    rationale: str
    content: dict[str, Any]
    evidence: dict[str, Any]
    step_id: str | None
    base_version: int
    status: WorkflowProposalStatus
    source_id: str | None
    created_at: datetime
    resolved_at: datetime | None
    resolved_by: "User | None"
    applied_version: int | None
    rejection_reason: str


@frozen
class CreatedWorkflowProposal:
    proposal: WorkflowProposalRecord
    # False when a retry with the same source_id returned the proposal it already made.
    created: bool


@frozen
class EditedEmailDesign:
    design: dict[str, Any]
    warnings: tuple[str, ...]


class EmailDesignRenderingNotConfigured(Exception):
    pass


class EmailDesignRenderFailed(Exception):
    pass


# pinned: analytics property values for the `workflows data suggestion*` events - renaming breaks dashboards
LifecycleStage = Literal["signup", "onboarding", "trial", "purchase", "churn_risk", "failure", "support", "other"]
# The step chips a suggestion card shows.
OutlineKind = Literal["email", "sms", "push", "slack", "webhook", "delay", "wait_until", "branch", "split", "action"]
DataSuggestionsStatus = Literal["ready", "generating", "ai_not_approved", "unavailable"]


@frozen
class DataSuggestion:
    id: str
    name: str
    description: str
    reason: str
    trigger_event: str
    weekly_count: int
    stage: LifecycleStage
    step_outline: tuple[OutlineKind, ...]
    # Prepared ahead of time with its workflow already built, so a click creates the draft without a model call.
    premade: bool = False


@frozen
class DataSuggestionsResult:
    status: DataSuggestionsStatus
    suggestions: tuple[DataSuggestion, ...]
    # The project's events that a build can wait on. Kept with the cards, so a build does not count events again.
    events: tuple[str, ...] = ()
    # Whether most of the project's app events come from its mobile SDKs. Kept with the cards for the same reason.
    mobile_first: bool = False


DataSuggestionBuildStatus = Literal["ready", "building", "failed"]


@frozen
class MissingInput:
    """A setting the draft leaves blank and the team must fill before enabling, like a webhook URL."""

    step_id: str
    step_name: str
    field: str


@frozen
class BuiltSuggestion:
    status: DataSuggestionBuildStatus
    # Set only when the status is ready.
    workflow: dict[str, Any] | None = None
    uses_saved_template: bool = False
    # Set only when the build saved the draft itself.
    workflow_id: str | None = None
    missing_inputs: tuple[MissingInput, ...] = ()


@frozen
class EventWorkflowsBuild:
    """Draft workflows built in the background for events a team picked, one per event at most."""

    status: DataSuggestionBuildStatus
    # Set only when the status is ready. Each id is a saved draft that never runs until enabled.
    workflow_ids: tuple[str, ...] = ()


@frozen
class PreparedIdeas:
    """What `prepare_workflow_ideas` did for one project."""

    status: DataSuggestionsStatus
    stored: tuple[str, ...] = ()
    failed_builds: int = 0


class DataSuggestionNotFound(Exception):
    """The suggestion id is unknown, usually because the cached suggestions expired."""


# not_yet: did one event but not the next one. regulars: did one event often. lapsed: did it before, not lately.
AudienceKind = Literal["not_yet", "regulars", "lapsed"]


@frozen
class AudienceSuggestion:
    id: str
    name: str
    description: str
    reason: str
    kind: AudienceKind
    event: str
    # The event the audience has not done yet. Set only for not_yet.
    missing_event: str | None
    window_days: int
    # How many times the event must happen in the window. Set only for regulars.
    min_count: int | None
    # Roughly how many people in the audience have an email address. None until counted, or when the count failed.
    reachable_count: int | None
    cohort_filters: dict[str, Any]


@frozen
class AudienceSuggestionsResult:
    status: DataSuggestionsStatus
    suggestions: tuple[AudienceSuggestion, ...]


class WorkflowIdeaAlreadyResolved(Exception):
    """The premade idea was already used."""


class EmailDraftSourceNotFound(Exception):
    """The project has no entity with that ID for the requested source."""


class EmailDraftSourceForbidden(Exception):
    """The user may not view the source entity, so its text must not be drafted from."""


@frozen
class EmailDraft:
    """A first draft of an email about an error, feature, survey, flag or cohort. Nothing is saved."""

    subject: str
    preheader: str
    html: str
    text: str
    generated_by: EmailDraftOrigin
    fallback_reason: EmailDraftFallbackReason | None = None


@frozen
class SetupStep:
    """One messaging setup step and whether the project has done it."""

    key: SetupStepKey
    done: bool


@frozen
class ImportNote:
    """What an import changed or left out of a workflow, for the team to review before enabling it."""

    level: WorkflowImportNoteLevel
    message: str
    # The workflow step the note is about, or None for the whole workflow.
    step_id: str | None = None
    step_name: str | None = None


@frozen
class TranslatedTransactionalEmail:
    """A Customer.io transactional message in one language, converted to PostHog's Liquid."""

    subject: str
    preheader: str
    html: str
    text: str
    reply_to: str
    # The team's PostHog sender with the message's from address, when it has one.
    from_integration_id: int | None
    from_name: str
    notes: tuple[str, ...]
    # The `message_data` keys the email reads, as `{{ variables.<name> }}`.
    variables: tuple[str, ...]
    # The Customer.io profile attributes it read, which the send now passes in `message_data.customer`.
    customer_attributes: tuple[str, ...]


@frozen
class TranslatedWorkflow:
    source_id: str
    name: str
    workflow: dict[str, Any]
    notes: tuple[ImportNote, ...]


@frozen
class ImportedEmail:
    """An email another tool's automation sends, already converted to Liquid."""

    subject: str
    html: str
    text: str = ""
    from_email: str = ""
    from_name: str = ""
    # The team's PostHog sender with that address, when it has one.
    sender_integration_id: int | None = None
    reply_to: str = ""
    # What to review about the email.
    notes: tuple[str, ...] = ()
    # Variables the tool fills from the contact by itself, when a step doesn't set them.
    contact_variables: tuple[str, ...] = ()
    # What to review about the sender, which doesn't apply when a step sets its own.
    sender_notes: tuple[str, ...] = ()
    # What to review about the subject, which doesn't apply when a step sets its own.
    subject_notes: tuple[str, ...] = ()


@frozen
class ImportedStepEmail:
    """What one automation step changes about the email it sends, already converted to Liquid."""

    subject: str = ""
    contact_variables: tuple[str, ...] = ()
    from_email: str = ""
    from_name: str = ""
    sender_integration_id: int | None = None
    reply_to: str = ""
    notes: tuple[str, ...] = ()


@frozen
class ProviderAutomationResult:
    # `skipped` when an earlier import of it still has its workflow.
    status: Literal["created", "skipped", "failed"]
    workflow_id: str | None
    notes: tuple[str, ...]


@frozen
class CampaignSource:
    """A Customer.io automation as its Journeys UI API returns it, with the templates its messages use."""

    campaign: dict[str, Any]
    actions: list[dict[str, Any]]
    templates: dict[str, dict[str, Any]]


@frozen
class ImportSender:
    """A PostHog email sender that an imported email sends from."""

    integration_id: int
    email: str
    name: str


@frozen
class ImportCategory:
    """The PostHog message category that stands in for a Customer.io subscription topic."""

    id: str
    category_type: str


@frozen
class ImportSegment:
    name: str
    # Customer.io's segment type: `dynamic`, or `static`/`manual` for a list people are added to by hand.
    type: str
    # The segment's rules, from `GET /v1/environments/{environment_id}/segments/{segment_id}`. Never its members.
    conditions: dict[str, Any] | None = None


@frozen
class SegmentCohortFilters:
    """A Customer.io segment's rules as cohort filters, or the rules no cohort filter matches exactly."""

    filters: dict[str, Any] | None
    untranslated: tuple[str, ...] = ()


@frozen
class ImportOptions:
    # Customer.io snippet name to its content, inlined wherever a message includes the snippet.
    snippets: dict[str, str]
    # Customer.io segment id to the PostHog cohort that stands in for it.
    segment_cohorts: dict[str, int]
    # Customer.io layout id to its HTML, which wraps the email body at `{{ content }}`.
    layouts: dict[str, str] = field(default_factory=dict)
    # Customer.io sender identity id to its email address.
    sender_addresses: dict[str, str] = field(default_factory=dict)
    # Lower-cased email address to the team's PostHog sender for it.
    senders: dict[str, ImportSender] = field(default_factory=dict)
    # Customer.io subscription topic id to the PostHog category made from it.
    topic_categories: dict[str, ImportCategory] = field(default_factory=dict)
    # Customer.io segment id to its name and type.
    segments: dict[str, ImportSegment] = field(default_factory=dict)
    # In a preview, the Customer.io segments a real import would turn into cohorts.
    pending_segment_cohorts: frozenset[str] = frozenset()


@frozen
class ImportContent:
    """Automations with the content PostHog read for them, and the options to translate them with."""

    sources: list[CampaignSource]
    options: ImportOptions
    # Per campaign id, what went wrong reading its content from Customer.io.
    fetch_notes: dict[str, tuple[ImportNote, ...]]
    fetched: bool


@dataclass(frozen=False)
class SnippetRoom:
    """How many more bytes of snippet and subject content one import request may inline, shared by every automation.

    Snippets and `{{ message.subject }}` are inlined by copy, so a short template that repeats a large one could grow
    without bound.
    """

    remaining: int = 5_000_000


@frozen
class RehostedWorkflow:
    """An imported workflow whose email images point at copies in the team's media library."""

    workflow: dict[str, Any]
    notes: tuple[ImportNote, ...]


@frozen
class EmailImageSource:
    """An email tool that hosts the images of the emails built in it."""

    # Starts the file name of every copy, so importing again finds it.
    key: str
    label: str
    hosts: tuple[str, ...] = ()
    # Every subdomain of these is an image host too.
    host_suffixes: tuple[str, ...] = ()


@frozen
class CopiedImages:
    """Source URL to media library URL, for every image that is in the library now."""

    copies: Mapping[str, str]
    downloads: int


@dataclass(frozen=False)
class ImageBudget:
    """How many more email images one import request may copy, and until when, shared by every automation in it."""

    remaining: int = 100
    # A `time.monotonic()` value. Downloads still running then are dropped, so a slow host can't hold the request.
    deadline: float = field(default_factory=lambda: time.monotonic() + 60)
    # False when the caller's token can't write to the media library, so nothing is copied.
    can_upload: bool = True


@frozen
class PreviousImport:
    """The earlier import of a source object, when there is one."""

    record_id: UUID | None
    hog_flow_id: UUID | None
    hog_flow_is_draft: bool
    hog_flow_created_by_id: int | None = None


@frozen
class WorkflowImportRecord:
    id: UUID
    source: str
    source_id: str
    source_name: str
    hog_flow_id: UUID | None
    notes: tuple[dict[str, Any], ...]
    updated_at: datetime
    hog_flow_created_by_id: int | None = None


class PushTokenImportInvalid(Exception):
    """The upload cannot be used. The message is shown to the person who sent it."""


class PushTokenImportNotFound(LookupError):
    pass


@frozen
class PushTokenImportRowFailure:
    line: int
    distinct_id: str
    device_token_suffix: str
    reason: PushTokenImportRowFailureReason
    detail: str


@frozen
class PushTokenImportRecord:
    id: UUID
    integration_id: int
    status: PushTokenImportStatus
    create_missing_persons: bool
    total_devices: int
    processed_devices: int
    imported_devices: int
    failed_devices: int
    unknown_person_devices: int
    duplicate_lines: int
    failures: tuple[PushTokenImportRowFailure, ...]
    can_import_unknown_persons: bool
    error: str
    created_at: datetime
    finished_at: datetime | None


@frozen
class SandboxSenderStatus:
    integration_id: int | None
    from_address: str
    display_name: str
    organization_blocked: bool
    adoption_enabled: bool


@frozen
class ConversionGoalBackfill:
    workflows_read: int
    revisions_read: int
    goals_found: int


@frozen
class TeamMemberSlackDm:
    recipient: str
    text: str


@frozen
class TeamMemberSlackDmResult:
    outcome: TeamMemberSlackDmOutcome
    detail: str
    slack_user_id: str | None = None


class TeamMemberSlackDmIntegrationNotFound(Exception):
    """The Slack integration is not one of this project's."""


class TeamMemberSlackDmUndeliverable(Exception):
    """The message cannot reach the recipient. The text goes verbatim to the workflow logs."""


class TeamMemberSlackDmInFlight(Exception):
    """Another attempt of the same workflow step is still sending this message."""


class TeamMemberSlackDmLookupUnavailable(Exception):
    """Slack could not look up the member right now. Nothing was sent, so the caller can retry."""


@frozen
class ReceivedEmailSummary:
    id: UUID
    from_address: str
    from_name: str
    subject: str
    to: tuple[str, ...]
    cc: tuple[str, ...]
    envelope_recipients: tuple[str, ...]
    message_id: str
    received_at: datetime
    status: ReceivedEmailStatus
    filter_reason: str
    content_status: InboundEmailContentStatus
    sender_verified: bool
    auto_submitted: bool
    attachment_count: int
    size_bytes: int
    spam: str
    person_id: UUID | None
    person_distinct_id: str
    original_message_id: UUID | None
    original_workflow_id: UUID | None
    match_method: str


@frozen
class ReceivedEmailAttachment:
    id: int
    filename: str
    content_type: str
    size: int
    content_id: str
    inline: bool
    download_url: str | None
    expires_at: datetime


@frozen
class ReceivedEmailDetail:
    summary: ReceivedEmailSummary
    envelope_from: str
    reply_to: tuple[str, ...]
    in_reply_to: str
    spf: str
    dkim: str
    dmarc: str
    virus: str
    text: str
    html: str
    reply_text: str
    body_truncated: bool
    headers: tuple[tuple[str, str], ...]
    attachments: tuple[ReceivedEmailAttachment, ...]
    attachments_dropped: int
    raw_download_url: str | None
    raw_expires_at: datetime


@frozen
class ReceivedEmailPage:
    results: tuple[ReceivedEmailSummary, ...]
    has_more: bool
    filtered_count: int
    has_any_email: bool


@frozen
class InboundDomain:
    id: UUID
    domain: str
    kind: InboundEmailDomainKind
    status: InboundEmailDomainStatus
    mx_checked_at: datetime | None
    activated_at: datetime | None
    daily_limit_reached_at: datetime | None
    created_at: datetime


@frozen
class InboundDomainsOverview:
    domains: tuple[InboundDomain, ...]
    generated_addresses_available: bool
    verified_sending_domains: tuple[str, ...]
    mx_host: str
    mx_priority: int
    default_subdomain: str
    retention_days: int


@frozen
class InboundDomainCheck:
    domain: InboundDomain
    state: str
    found: tuple[str, ...]


@frozen
class DomainPreflightResult:
    domain: str
    eligible: bool
    reason: str
    verified_parent: str
    whole_domain: bool
    existing_mx: tuple[str, ...]
    points_here: bool
    dns_answered: bool


class InboundDomainError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
