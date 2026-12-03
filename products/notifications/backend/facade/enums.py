from enum import Enum
from typing import Union

from posthog.scopes.catalog import APIScopeObject


class NotificationType(str, Enum):
    COMMENT_MENTION = "comment_mention"
    ALERT_FIRING = "alert_firing"
    ISSUE_ASSIGNED = "issue_assigned"
    APPROVAL_REQUESTED = "approval_requested"
    APPROVAL_RESOLVED = "approval_resolved"
    EXPERIMENT_CONCLUDED = "experiment_concluded"
    PIPELINE_FAILURE = "pipeline_failure"
    PROJECT_CREATED = "project_created"
    USAGE_SPIKE = "usage_spike"
    REMINDER = "reminder"
    WEB_ANALYTICS_DIGEST = "web_analytics_digest"
    ACHIEVEMENT_UNLOCKED = "achievement_unlocked"
    SUBSCRIPTION_NUDGE = "subscription_nudge"
    EMAIL_REPUTATION = "email_reputation"
    MATERIALIZATION_FAILURE = "materialization_failure"
    NOTIFICATION_SETTINGS_CHANGED = "notification_settings_changed"
    DATA_QUALITY_CHECK_FAILURE = "data_quality_check_failure"
    WORKFLOW_SUGGESTION = "workflow_suggestion"
    WAREHOUSE_SUGGESTION_ASSIGNED = "warehouse_suggestion_assigned"
    FEATURE_FLAG_FAILURE = "feature_flag_failure"
    FIRST_REPORT_COMPLETED = "first_report_completed"
    REPORT_CLAIM_TAKEN_OVER = "report_claim_taken_over"
    ALERT_DESTINATION_REFUSED = "alert_destination_refused"
    MESSAGING_WORKFLOW_FAILING = "messaging_workflow_failing"
    MESSAGING_BROADCAST_FAILED = "messaging_broadcast_failed"
    MESSAGING_TRANSACTIONAL_REJECTED = "messaging_transactional_rejected"


class DeliveryPolicy(str, Enum):
    RESPECT_PREFERENCES = "respect_preferences"
    # Reaches every recipient who may see it, whatever their per-type mute, for notices about work that stays
    # broken until someone acts.
    MANDATORY = "mandatory"


class Priority(str, Enum):
    NORMAL = "normal"
    CRITICAL = "critical"


# Discriminator for transient "resource edited elsewhere" realtime events. These ride the
# notifications SSE transport but are NOT inbox notifications (no NotificationEvent row, no unread
# count) — see products.notifications.backend.logic.publish_resource_edited.
RESOURCE_EDITED_EVENT_TYPE = "resource_edited"


class TargetType(str, Enum):
    USER = "user"
    TEAM = "team"
    ORGANIZATION = "organization"
    ROLE = "role"


class SourceType(str, Enum):
    REPLAY = "replay"
    NOTEBOOK = "notebook"
    INSIGHT = "insight"
    FEATURE_FLAG = "feature_flag"
    DASHBOARD = "dashboard"
    SURVEY = "survey"
    EXPERIMENT = "experiment"
    ERROR_TRACKING = "error_tracking"
    CUSTOMER_ANALYTICS = "customer_analytics"
    TICKET = "ticket"
    REPLAY_OBSERVATION = "replay_observation"


class NotificationOnlyResourceType(str, Enum):
    """Resource types that only exist in the notification system (no AC counterpart)."""

    PIPELINE = "pipeline"
    APPROVAL = "approval"
    COMMENT = "comment"


# Derived from APIScopeObject (used by ACCESS_CONTROL_RESOURCES) — keep in sync
# if ACCESS_CONTROL_RESOURCES changes its element type
type NotificationResourceType = Union[APIScopeObject, NotificationOnlyResourceType]
