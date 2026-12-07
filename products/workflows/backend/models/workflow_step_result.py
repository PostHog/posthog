from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin


class WorkflowStepResult(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    workflow = models.ForeignKey("workflows.HogFlow", on_delete=models.CASCADE)
    invocation_id = models.UUIDField()
    dispatch_key = models.CharField(max_length=256)
    step = models.CharField(max_length=200)
    status = models.CharField(max_length=16, default="running")
    result = models.JSONField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workflow", "dispatch_key"], name="workflow_step_result_dispatch")
        ]
        indexes = [models.Index(fields=["workflow", "invocation_id"], name="workflow_step_result_run")]
