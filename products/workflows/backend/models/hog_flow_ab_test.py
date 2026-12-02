from django.db import models
from django.db.models.functions import Now

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from products.workflows.backend.facade.enums import HogFlowABTestStatus


class HogFlowABTest(TeamScopedRootMixin, UUIDModel):
    """The state of one `ab_test` step's test. The arms and metric are defined in the step's config;
    this row keeps a snapshot of them from the start, so a later edit can't change a running test."""

    Status = HogFlowABTestStatus

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["hog_flow", "action_id"],
                condition=models.Q(status="running"),
                name="unique_running_hogflow_ab_test",
            ),
        ]

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    hog_flow = models.ForeignKey("workflows.HogFlow", on_delete=models.CASCADE, related_name="ab_tests")
    action_id = models.CharField(max_length=200, help_text="The id of the ab_test step that runs this test.")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.RUNNING.value)
    arms = models.JSONField(help_text="The step's [{key, weight}] at start, control first.")
    metric = models.JSONField(help_text="The step's metric at start, with the conversion goal when it is one.")
    winner = models.CharField(max_length=64, null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"HogFlowABTest {self.id} ({self.hog_flow_id}/{self.action_id})"


class HogFlowABTestAssignment(TeamScopedRootMixin):
    """The arm a person got in a test. The first claim wins, so a person keeps one arm for the test's life."""

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["test", "person_id"], name="unique_hogflow_ab_test_person"),
        ]
        indexes = [
            models.Index(fields=["test", "assigned_at"], name="hogflow_ab_assign_test_at"),
        ]

    # The Node worker inserts these rows with raw SQL, so a column it leaves out needs a database default.
    id = models.BigAutoField(primary_key=True)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    test = models.ForeignKey(HogFlowABTest, on_delete=models.CASCADE, related_name="assignments")
    person_id = models.UUIDField()
    arm = models.CharField(max_length=64)
    run_id = models.CharField(max_length=200, help_text="The workflow run that claimed the arm.")
    assigned_at = models.DateTimeField(db_default=Now())

    def __str__(self) -> str:
        return f"HogFlowABTestAssignment {self.test_id} {self.person_id} -> {self.arm}"
