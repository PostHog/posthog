from enum import StrEnum

from posthog.enums import LabeledStrEnum


class EmailTrackingConsentMode(StrEnum):
    # No consent enforcement: tracking follows the email step's own setting only.
    OFF = "off"
    # Track by default; suppress tracking for recipients who have opted out.
    OPT_OUT = "opt_out"
    # Do not track unless the recipient has explicitly opted in.
    OPT_IN = "opt_in"


# The labels Django's TextChoices derived from the member names, so the model field and the API
# schema keep the same choices.
EMAIL_TRACKING_CONSENT_MODE_CHOICES = [
    (mode.value, mode.name.replace("_", " ").title()) for mode in EmailTrackingConsentMode
]


class HogFlowTemplateScope(LabeledStrEnum):
    """Visibility of the workflow template"""

    ONLY_TEAM = "team", "Only team"
    ORGANIZATION = "organization", "Organization"
    GLOBAL = "global", "Global"


class HogFlowTemplateExitCondition(LabeledStrEnum):
    CONVERSION = "exit_on_conversion"
    TRIGGER_NOT_MATCHED = "exit_on_trigger_not_matched"
    TRIGGER_NOT_MATCHED_OR_CONVERSION = "exit_on_trigger_not_matched_or_conversion"
    ONLY_AT_END = "exit_only_at_end"


class HogFlowBatchJobState(LabeledStrEnum):
    WAITING = "waiting"
    QUEUED = "queued"
    ACTIVE = "active"
    COMPLETED = "completed"
    # Set after a completed run settles with some of its sends errored, and the rest sent.
    PARTIALLY_FAILED = "partially_failed", "Partially failed"
    CANCELLED = "cancelled"
    # The run could not fan out to its audience, or it settled with every send errored.
    FAILED = "failed"


class HogFlowBatchJobAudienceStatus(LabeledStrEnum):
    RESOLVING = "resolving"
    READY = "ready"
    FAILED = "failed"


class HogFlowScheduleStatus(LabeledStrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"  # RRULE exhausted (COUNT/UNTIL reached)


class WorkflowProposalStatus(LabeledStrEnum):
    SUGGESTED = "suggested", "Suggested"
    APPROVED = "approved", "Approved"
    REJECTED = "rejected", "Rejected"
    APPLIED = "applied", "Applied"


class WorkflowIdeaStatus(LabeledStrEnum):
    SUGGESTED = "suggested", "Suggested"
    ACCEPTED = "accepted", "Accepted"
    DISMISSED = "dismissed", "Dismissed"


class WorkflowIdeaSource(LabeledStrEnum):
    MANUAL = "manual", "Manual"
    SCOUT = "scout", "Scout"


class WorkflowImportSource(LabeledStrEnum):
    CUSTOMERIO = "customerio", "Customer.io"
    RESEND = "resend", "Resend"


class WorkflowImportRequestSource(LabeledStrEnum):
    CUSTOMERIO = "customerio", "Customer.io"


class WorkflowImportNoteLevel(LabeledStrEnum):
    # The step behaves differently in PostHog, and the note says how.
    APPROXIMATED = "approximated", "Approximated"
    # The setting has no PostHog equivalent and was left out.
    UNSUPPORTED = "unsupported", "Unsupported"
    # The step is imported but needs a setting only the team can give, like an email sender.
    NEEDS_INPUT = "needs_input", "Needs input"


class WorkflowImportStatus(LabeledStrEnum):
    PREVIEW = "preview", "Preview"
    CREATED = "created", "Created"
    UPDATED = "updated", "Updated"
    SKIPPED = "skipped", "Skipped"
    FAILED = "failed", "Failed"


class WorkflowImportSegmentCohortStatus(LabeledStrEnum):
    CREATED = "created", "Created"
    REUSED = "reused", "Reused"
    WOULD_CREATE = "would_create", "Would create"
    NOT_CONVERTED = "not_converted", "Not converted"


class HogFlowState(LabeledStrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    ARCHIVED = "archived"


class HogFlowABTestMetric(LabeledStrEnum):
    CONVERSION = "conversion"
    CLICKS = "clicks"


class HogFlowWarningCode(LabeledStrEnum):
    TEST_SENDER_LIVE = "test_sender_live", "Test sender live"


class HogFlowOriginProduct(LabeledStrEnum):
    """The product surface that owns a workflow. Null for workflows built in the workflows UI or the API."""

    LOOPS = "loops", "Loops"
    BROADCASTS = "broadcasts", "Broadcasts"
    TRANSACTIONAL_EMAILS = "transactional_emails", "Transactional emails"
    TRANSACTIONAL_EMAIL_KEYS = "transactional_email_keys", "Transactional email keys"
    TRANSACTIONAL_PUSH = "transactional_push", "Transactional push notifications"


class MessageChannel(LabeledStrEnum):
    EMAIL = "email", "Email"
    SMS = "sms", "SMS"
    PUSH = "push", "Push"


class WorkflowKind(LabeledStrEnum):
    MESSAGING = "messaging", "Messaging workflow"
    AUTOMATION = "automation", "Automation"
    LOOP = "loop", "Loop"
    BROADCAST = "broadcast", "Broadcast"
    TRANSACTIONAL_EMAIL = "transactional_email", "Transactional email"
    TRANSACTIONAL_PUSH = "transactional_push", "Transactional push notification"


class HogFlowEmailSendingPausedBy(LabeledStrEnum):
    AUTO = "auto", "auto"
    STAFF = "staff", "staff"


class HogFlowExitCondition(LabeledStrEnum):
    # The same choices as HogFlowTemplateExitCondition, kept as a separate class so each owner keeps its
    # own enum and the shared OpenAPI component name does not change.
    CONVERSION = "exit_on_conversion"
    TRIGGER_NOT_MATCHED = "exit_on_trigger_not_matched"
    TRIGGER_NOT_MATCHED_OR_CONVERSION = "exit_on_trigger_not_matched_or_conversion"
    ONLY_AT_END = "exit_only_at_end"


class EmailDraftSource(LabeledStrEnum):
    ERROR_TRACKING = "error_tracking", "Error tracking issue"
    EARLY_ACCESS = "early_access", "Early access feature"
    SURVEY = "survey", "Survey"
    FEATURE_FLAG = "feature_flag", "Feature flag"
    COHORT = "cohort", "Cohort"


class EmailDraftOrigin(LabeledStrEnum):
    AI = "ai", "AI"
    TEMPLATE = "template", "Template"


class EmailDraftFallbackReason(LabeledStrEnum):
    AI_NOT_APPROVED = "ai_not_approved", "The organization has not approved AI data processing"
    GATEWAY_UNCONFIGURED = "gateway_unconfigured", "The AI gateway is not configured"
    RATE_LIMITED = "rate_limited", "The project used its hourly AI drafts"
    TIMEOUT = "timeout", "The model took too long"
    MODEL_ERROR = "model_error", "The model call failed"
    INVALID_OUTPUT = "invalid_output", "The model returned an unusable draft"


# pinned: step keys in the setup status API - renaming breaks agents that read them
class SetupStepKey(LabeledStrEnum):
    CHANNEL = "channel", "Channel"
    DOMAIN = "domain", "Domain"
    OPT_OUTS = "opt-outs", "Opt-outs"
    SENDING_RULES = "sending-rules", "Sending rules"
    EMAIL_TEMPLATE = "email-template", "Email template"
    FIRST_WORKFLOW = "first-workflow", "First workflow"


class RealtimeAudienceCohortState(LabeledStrEnum):
    """How far a realtime cohort audience's membership has come, as the audience size response reports it."""

    READY = "ready", "Ready"
    BUILDING = "building", "Building"
    REBUILDING = "rebuilding", "Rebuilding"
    NEEDS_ATTENTION = "needs_attention", "Needs attention"


class EmailDomainSetupMethod(LabeledStrEnum):
    AUTO = "auto", "Domain Connect"
    MANUAL = "manual", "Manual DNS records"


class EmailDomainSetupStatus(LabeledStrEnum):
    NOT_STARTED = "not_started", "Not started"
    PENDING = "pending", "Waiting for DNS records"
    RECORDS_FOUND = "records_found", "Records found, waiting for verification"
    VERIFIED = "verified", "Verified"
    TEMPORARY_FAILURE = "temporary_failure", "Temporary failure"
    FAILED = "failed", "Failed"


class EmailDomainSetupRecordKind(LabeledStrEnum):
    VERIFICATION = "verification", "Domain ownership"
    DKIM = "dkim", "DKIM signing"
    SPF = "spf", "SPF"
    MAIL_FROM_MX = "mail_from_mx", "MAIL FROM MX"
    MAIL_FROM_SPF = "mail_from_spf", "MAIL FROM SPF"
    DMARC = "dmarc", "DMARC"
    ORGANIZATION = "organization", "Organization ownership"


class EmailDomainSetupRecordType(LabeledStrEnum):
    TXT = "TXT", "TXT"
    CNAME = "CNAME", "CNAME"
    MX = "MX", "MX"


class EmailDomainSetupRecordStatus(LabeledStrEnum):
    PENDING = "pending", "Not found yet"
    FOUND = "found", "Found in DNS"
    VERIFIED = "verified", "Verified"


class EmailDomainSetupStepKey(LabeledStrEnum):
    DOMAIN_ADDED = "domain_added", "Domain added"
    RECORDS_FOUND = "records_found", "DNS records found"
    VERIFIED = "verified", "Verified"


class EmailDomainSetupStepState(LabeledStrEnum):
    DONE = "done", "Done"
    PENDING = "pending", "Pending"
    FAILED = "failed", "Failed"


class PushTokenImportStatus(LabeledStrEnum):
    RUNNING = "running", "Import running"
    COMPLETED = "completed", "Import completed"
    CANCELLED = "cancelled", "Import cancelled"
    FAILED = "failed", "Import failed"


class PushTokenImportRowFailureReason(LabeledStrEnum):
    INVALID_ROW = "invalid_row", "The line is missing a value or a value is too long"
    UNKNOWN_PERSON = "unknown_person", "No person has this distinct ID"
    TOKEN_MISMATCH = "token_mismatch", "The token does not fit this channel"
    NOT_STORED = "not_stored", "The device was not stored"
    PERSON_PROCESSING_DISABLED = "person_processing_disabled", "Person processing is off for this person"


class TeamMemberSlackDmOutcome(LabeledStrEnum):
    SENT = "sent"
    SKIPPED = "skipped"


class MessagingOverviewPreset(LabeledStrEnum):
    LAST_24_HOURS = "24h", "Last 24 hours"
    LAST_7_DAYS = "7d", "Last 7 days"
    LAST_30_DAYS = "30d", "Last 30 days"
    LAST_90_DAYS = "90d", "Last 90 days"


class MessagingOverviewTab(LabeledStrEnum):
    ALL = "all", "All"
    NEEDS_ATTENTION = "needs_attention", "Needs attention"
    LIVE = "live", "Live"
    SCHEDULED = "scheduled", "Scheduled"
    PAUSED = "paused", "Paused"
    DRAFTS = "drafts", "Drafts"


class MessagingOverviewKind(LabeledStrEnum):
    WORKFLOW = "workflow", "Workflow"
    BROADCAST = "broadcast", "Broadcast"
    TRANSACTIONAL = "transactional", "Transactional"


class MessagingAttentionReason(LabeledStrEnum):
    EMAIL_SENDING_PAUSED = "email_sending_paused", "Email sending paused"
    BROADCAST_FAILED = "broadcast_failed", "Broadcast failed"
    BOUNCE_RATE_HIGH = "bounce_rate_high", "Bounce rate high"
    COMPLAINT_RATE_HIGH = "complaint_rate_high", "Complaint rate high"
    FAILURE_RATE_HIGH = "failure_rate_high", "Failure rate high"
    WORKFLOW_EMAIL_PAUSED = "workflow_email_paused", "Workflow email paused"


class MessagingHealthStatus(LabeledStrEnum):
    HEALTHY = "healthy", "Healthy"
    WARNING = "warning", "Warning"
    CRITICAL = "critical", "Critical"
    NO_DATA = "no_data", "No data"


class MessagingFailureKind(StrEnum):
    WORKFLOW_FAILING = "workflow_failing"


class NoticeSkipReason(StrEnum):
    FLAG_OFF = "flag_off"
    DEDUPED = "deduped"
    NO_RECIPIENTS = "no_recipients"
