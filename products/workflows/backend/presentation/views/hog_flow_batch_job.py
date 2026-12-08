import structlog
from rest_framework import serializers

from posthog.api.shared import UserBasicSerializer

from products.workflows.backend.facade.enums import (
    HogFlowABTestDecidedArm,
    HogFlowABTestDecisionReason,
    HogFlowABTestMetric,
    HogFlowABTestMode,
    HogFlowBatchJobState,
)

logger = structlog.get_logger(__name__)

BATCH_RUN_STATUS_HELP_TEXT = (
    "Status of the batch run. waiting: the audience's cohort is still calculating. queued and active: the run "
    "is enrolling its audience. completed: the whole audience was enrolled. When every enrolled person's run "
    "has ended, or a day after the run completed, PostHog checks for errored sends. A completed run stays "
    "completed when no send errored, becomes "
    "partially_failed when some sends errored, and becomes failed when every send errored. failed also means "
    "the run could not enroll its audience. cancelled: someone stopped the run. A send errors when its step "
    "throws, for example on a template that does not render. Provider failures such as bounces are not errored "
    "sends; read them from the run's metrics."
)


class HogFlowBatchJobSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="ID of the batch run.")
    status = serializers.ChoiceField(
        choices=HogFlowBatchJobState.choices,
        required=False,
        help_text=BATCH_RUN_STATUS_HELP_TEXT,
    )
    hog_flow = serializers.UUIDField(source="hog_flow_id", help_text="ID of the workflow this batch run belongs to.")
    filters = serializers.JSONField(
        read_only=True,
        help_text="Audience snapshot the run fanned out to, taken from the workflow's batch trigger filters.",
    )
    variables = serializers.JSONField(required=False, help_text="Variable value overrides applied to this run.")
    created_at = serializers.DateTimeField(read_only=True, help_text="When the batch run was created.")
    created_by = UserBasicSerializer(read_only=True, help_text="User who started the batch run.")
    updated_at = serializers.DateTimeField(read_only=True, help_text="When the batch run was last updated.")

    def validate_status(self, value: str) -> str:
        # A waiting run is one PostHog has not dispatched yet, and stopping it skips the workers.
        if value == HogFlowBatchJobState.WAITING:
            raise serializers.ValidationError(
                "PostHog sets 'waiting' itself while the audience's cohort calculates. Leave the status out."
            )
        return value


class HogFlowBatchJobCancelResponseSerializer(serializers.Serializer):
    """
    Response from the batch job cancel endpoint. Stopping is asynchronous: this call flags the
    run's audience fan-out and its in-flight child runs, and the workflow workers terminate
    them shortly after. Messages already sent are not recalled.
    """

    status = serializers.ChoiceField(
        choices=HogFlowBatchJobState.choices,
        help_text="The batch run's status after this request. 'cancelled' once every in-flight run is flagged; "
        "a completion that raced the stop wins and is reported instead.",
    )
    marked = serializers.IntegerField(help_text="In-flight runs newly flagged for cancellation by this request.")
    remaining = serializers.IntegerField(
        help_text="In-flight runs of this batch not yet flagged. Non-zero on very large runs; call again."
    )
    done = serializers.BooleanField(help_text="True when no in-flight runs of this batch remain unflagged.")


class BroadcastABTestArmSerializer(serializers.Serializer):
    samples = serializers.IntegerField(help_text="People in this arm the test counted.")
    rate = serializers.FloatField(help_text="Share of those people who reached the metric, from 0 to 1.")


class BroadcastABTestResultsSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(
        choices=HogFlowABTestMode.choices,
        help_text="split: each variant went to half the audience. pilot: each went to 10%, and the rest of the "
        "audience gets the decided variant at the deadline.",
    )
    metric = serializers.ChoiceField(
        choices=HogFlowABTestMetric.choices, help_text="clicks: link clicks. conversion: the broadcast's goal."
    )
    deadline_hours = serializers.IntegerField(help_text="Hours from the pilot's end to judging it.")
    experiment_id = serializers.IntegerField(help_text="The experiment that counts this send's results.")
    pilot_ended_at = serializers.DateTimeField(
        allow_null=True, help_text="Pilot only. When every pilot email had been sent, skipped or failed."
    )
    deadline = serializers.DateTimeField(allow_null=True, help_text="Pilot only. When the pilot is judged.")
    decided_arm = serializers.ChoiceField(
        choices=HogFlowABTestDecidedArm.choices,
        allow_null=True,
        help_text="Pilot only. The variant the rest of the audience gets: control is variant A, test is variant B.",
    )
    decision_reason = serializers.ChoiceField(
        choices=HogFlowABTestDecisionReason.choices,
        allow_null=True,
        help_text="judged: read at the deadline. judge_failed: the results couldn't be read within an hour of the "
        "deadline, so control was sent. tests_off: A/B tests were turned off for the project.",
    )
    decided_at = serializers.DateTimeField(allow_null=True, help_text="When the pilot was decided.")
    released_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When the rest of the audience started getting the decided variant. Null after a decision means "
        "the release hasn't started yet, or failed when the verdict says so.",
    )
    control = BroadcastABTestArmSerializer(
        allow_null=True, help_text="Variant A, or null when the results couldn't be read."
    )
    test = BroadcastABTestArmSerializer(
        allow_null=True, help_text="Variant B, or null when the results couldn't be read."
    )
    lift = serializers.FloatField(
        allow_null=True, help_text="Variant B's rate relative to variant A's, as a fraction: 0.2 is 20% higher."
    )
    test_chance_to_win = serializers.FloatField(
        allow_null=True,
        help_text="The chance variant B beats variant A, from 0 to 1, or null before there's enough data.",
    )
    verdict = serializers.CharField(help_text="The result in one plain sentence, as the broadcast report shows it.")


class BroadcastPilotEstimateSerializer(serializers.Serializer):
    expected_outcomes_per_arm = serializers.IntegerField(
        help_text="Link clicks or goal conversions one 10% pilot variant can expect by the deadline, from the "
        "project's broadcasts of the last 30 days."
    )
    required_outcomes_per_arm = serializers.IntegerField(
        help_text="The fewest expected outcomes per variant that a pilot send accepts."
    )
    deadline_hours = serializers.IntegerField(help_text="The deadline the estimate assumes, in hours.")
