from django.db import models

from posthog.models.utils import RootTeamMixin, UUIDTModel

from products.workflows.backend.facade.enums import HogFlowScheduleStatus

# Trigger types that use HogFlowSchedule for recurring execution
SCHEDULED_TRIGGER_TYPES = ("batch", "schedule")


class HogFlowSchedule(RootTeamMixin, UUIDTModel):
    """
    A recurring schedule definition for a HogFlow.
    Multiple schedules per workflow are supported, each with their own
    RRULE, timezone, and variable overrides.
    """

    Status = HogFlowScheduleStatus

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    hog_flow = models.ForeignKey("workflows.HogFlow", on_delete=models.CASCADE, related_name="schedules")
    rrule = models.TextField()
    starts_at = models.DateTimeField()
    timezone = models.CharField(max_length=64, default="UTC")
    variables = models.JSONField(default=dict)  # {key: value} overrides, merged with HogFlow defaults at execution
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE.value)
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # A one-time A/B broadcast send's experiment, started when scheduled, and the id its run will take.
    ab_test = models.JSONField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"HogFlowSchedule {self.id} ({self.rrule}, {self.status})"
