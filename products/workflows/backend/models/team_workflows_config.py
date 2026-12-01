from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from posthog.models.team import Team

from products.workflows.backend.facade.enums import EMAIL_TRACKING_CONSENT_MODE_CHOICES, EmailTrackingConsentMode


class TeamWorkflowsConfig(models.Model):
    team = models.OneToOneField(Team, on_delete=models.CASCADE, primary_key=True, related_name="+")

    capture_workflows_engagement_events = models.BooleanField(default=False)

    email_tracking_consent_mode = models.CharField(
        max_length=16, choices=EMAIL_TRACKING_CONSENT_MODE_CHOICES, default=EmailTrackingConsentMode.OFF.value
    )

    email_sending_suspended_at = models.DateTimeField(null=True, blank=True)
    email_sending_suspension_reason = models.TextField(blank=True, default="")

    ses_tenant_sending_status = models.CharField(max_length=32, blank=True, default="", db_default="")
    ses_tenant_reputation_impact = models.CharField(max_length=32, blank=True, default="", db_default="")
    ses_tenant_state_synced_at = models.DateTimeField(null=True, blank=True)

    email_sending_tier = models.IntegerField(default=0, db_default=0)
    email_sending_tier_updated_at = models.DateTimeField(null=True, blank=True)
    email_sending_tier_demoted_at = models.DateTimeField(null=True, blank=True)
    email_sending_tier_pinned = models.BooleanField(default=False, db_default=False)

    default_email_integration_id = models.BigIntegerField(null=True, blank=True)
    email_utm_tags_enabled = models.BooleanField(default=False, db_default=False)
    email_utm_params = models.JSONField(default=dict, db_default={}, blank=True)
    email_workflow_run_link_tag_enabled = models.BooleanField(default=True, db_default=True)

    workflow_task_rate_limit_per_day = models.IntegerField(null=True, blank=True, validators=[MinValueValidator(0)])
    workflow_task_team_rate_limit_per_day = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)]
    )
    replay_vision_scan_rate_limit_per_day = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)]
    )
    replay_vision_scan_team_rate_limit_per_day = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)]
    )

    marketing_frequency_cap_max_messages = models.IntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    marketing_frequency_cap_window_days = models.IntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    marketing_frequency_cap_hold_hours = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(168)]
    )
