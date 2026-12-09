from django.db import models

AUTOMATED_UPDATE_SLACK_CHANNEL_IDS = "automated_update_slack_channel_ids"


class Channel(models.TextChoices):
    WIDGET = "widget", "Widget"
    EMAIL = "email", "Email"
    SLACK = "slack", "Slack"
    TEAMS = "teams", "Microsoft Teams"
    GITHUB = "github", "GitHub"


class ChannelDetail(models.TextChoices):
    # Slack sub-types
    SLACK_CHANNEL_MESSAGE = "slack_channel_message", "Channel message"
    SLACK_BOT_MENTION = "slack_bot_mention", "Bot mention"
    SLACK_EMOJI_REACTION = "slack_emoji_reaction", "Emoji reaction"
    # Teams sub-types
    TEAMS_CHANNEL_MESSAGE = "teams_channel_message", "Teams channel message"
    TEAMS_BOT_MENTION = "teams_bot_mention", "Teams bot mention"
    # Widget sub-types
    WIDGET_EMBEDDED = "widget_embedded", "Widget"
    WIDGET_API = "widget_api", "API"
    # GitHub sub-types
    GITHUB_ISSUE = "github_issue", "GitHub issue"


class TicketStatus(models.TextChoices):
    NEW = "new", "New"
    OPEN = "open", "Open"
    PENDING = "pending", "Pending"
    ON_HOLD = "on_hold", "On hold"
    RESOLVED = "resolved", "Resolved"


class LastMessageFrom(models.TextChoices):
    """Who wrote a ticket's latest customer-visible message."""

    CUSTOMER = "customer", "Customer"
    TEAMMATE = "teammate", "Teammate"
    AI = "ai", "AI"
    WORKFLOW = "workflow", "Workflow"


# The class name feeds the derived OpenAPI component name TicketStatusEnum.
# Status is an alias for the many callers that import the short name.
Status = TicketStatus


class Priority(models.TextChoices):
    LOW = "low", "Low"
    MEDIUM = "medium", "Medium"
    HIGH = "high", "High"
    CRITICAL = "critical", "Critical"


class ExternalIssueStatusCategory(models.TextChoices):
    """Where a linked tracker issue is in its workflow, in terms every tracker maps to."""

    OPEN = "open", "Open"
    IN_PROGRESS = "in_progress", "In progress"
    DONE = "done", "Done"
    CANCELED = "canceled", "Canceled"


class ExternalResourceType(models.TextChoices):
    """What a link to a tracker points at. Only GitHub links can point at a pull request."""

    ISSUE = "issue", "Issue"
    PULL_REQUEST = "pull_request", "Pull request"


class ExternalPullRequestState(models.TextChoices):
    OPEN = "open", "Open"
    DRAFT = "draft", "Draft"
    MERGED = "merged", "Merged"
    CLOSED = "closed", "Closed"


class TicketMessageType(models.TextChoices):
    CUSTOMER_MESSAGE = "customer_message", "Customer message"
    SENT_REPLY = "sent_reply", "Sent reply"
    INTERNAL_NOTE = "internal_note", "Internal note"
    AI_DRAFT = "ai_draft", "AI draft"


class AiFeedbackReason(models.TextChoices):
    WRONG_FACTS = "wrong_facts", "Wrong or made-up facts"
    MISSED_QUESTION = "missed_question", "Missed the customer's question"
    TOO_VAGUE = "too_vague", "Too vague to act on"
    WRONG_TONE = "wrong_tone", "Wrong tone or style"
    SHOULD_NOT_RUN = "should_not_run", "Should not have run on this ticket"


class OrganizationIdSource(models.TextChoices):
    PERSON = "person", "Requester identity"
    SLACK_CHANNEL_ACCOUNT = "slack_channel_account", "Slack channel account"


class RuleType(models.TextChoices):
    TONE = "tone", "Tone"
    ESCALATION = "escalation", "Escalation"


# Workflow "Send message" posts with no PostHog user. Delivery treats this like an AI reply
# (outbound, no created_by). The name is what agents see on the ticket; channel delivery
# uses the support identity instead, so a customer never sees this label.
WORKFLOW_AUTHOR_TYPE = "workflow"
WORKFLOW_AUTHOR_NAME = "Workflow"
WORKFLOW_DISPATCH_KEY = "workflow_dispatch_key"
