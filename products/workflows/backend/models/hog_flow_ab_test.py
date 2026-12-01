from django.db import models
from django.db.models.functions import Now

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel

from products.workflows.backend.facade.enums import HogFlowABTestMetric, HogFlowABTestStatus


class HogFlowABTest(TeamScopedRootMixin, UUIDModel):
    """An A/B test run by one `ab_test` step of a workflow."""

    Status = HogFlowABTestStatus
    Metric = HogFlowABTestMetric

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    hog_flow = models.ForeignKey("workflows.HogFlow", on_delete=models.CASCADE, related_name="ab_tests")
    action_id = models.CharField(max_length=200, help_text="The id of the ab_test step that runs this test.")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT.value)
    arms = models.JSONField(
        help_text="[{key, weight, holdout?}] in branch edge order. The first arm is always 'control'."
    )
    winner = models.CharField(max_length=64, null=True, blank=True)
    metric = models.CharField(max_length=16, choices=Metric.choices)
    min_days = models.PositiveSmallIntegerField(default=7)
    min_per_arm = models.PositiveIntegerField(default=100)
    alpha = models.FloatField(default=0.05)
    results = models.JSONField(null=True, blank=True, help_text="Per-arm results, frozen when the test concludes.")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    concluded_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"HogFlowABTest {self.id} ({self.hog_flow_id}/{self.action_id})"


class HogFlowABTestAssignment(TeamScopedRootMixin):
    """The arm a person got in a test. The first claim wins, so a person keeps one arm for the test's life."""

    # The plugin server inserts these rows with raw SQL, so every column it leaves out has a database default.
    id = models.BigAutoField(primary_key=True)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    test = models.ForeignKey(HogFlowABTest, on_delete=models.CASCADE, related_name="assignments")
    person_id = models.UUIDField()
    arm = models.CharField(max_length=64)
    run_id = models.CharField(max_length=200, help_text="The workflow run that made the claim.")
    assigned_at = models.DateTimeField(db_default=Now())

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["test", "person_id"], name="unique_hogflow_ab_test_person"),
        ]

    def __str__(self) -> str:
        return f"HogFlowABTestAssignment {self.test_id} {self.person_id} -> {self.arm}"
