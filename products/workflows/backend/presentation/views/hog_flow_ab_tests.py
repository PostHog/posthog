from rest_framework import serializers

from products.workflows.backend.facade.enums import HogFlowABTestMetric, HogFlowABTestStatus


class HogFlowABTestArmSerializer(serializers.Serializer):
    key = serializers.RegexField(
        r"^[a-z0-9_-]{1,64}$",
        help_text="The arm's key: lowercase letters, digits, - and _. The first arm is always 'control'.",
    )
    weight = serializers.IntegerField(
        min_value=1, max_value=99, help_text="Percent of people this arm gets. The two weights sum to 100."
    )
    holdout = serializers.BooleanField(
        default=False,
        help_text="Challenger only. A holdout arm sends nothing: its branch edge goes straight to an exit step. "
        "Needs metric 'conversion'.",
    )


class HogFlowABTestCreateSerializer(serializers.Serializer):
    action_id = serializers.CharField(
        max_length=200,
        help_text="Id of the ab_test step that runs this test. The step can be added before or after the test.",
    )
    arms = HogFlowABTestArmSerializer(
        many=True,
        help_text="Exactly two arms in branch edge order: [{key: 'control', weight}, {key, weight, holdout?}].",
    )
    metric = serializers.ChoiceField(
        choices=HogFlowABTestMetric.choices,
        help_text="What picks the winner: 'conversion' (the workflow's conversion goal) or 'link_clicks' "
        "(clicks on links in the arm's emails).",
    )

    def validate(self, data: dict) -> dict:
        arms = data["arms"]
        if len(arms) != 2:
            raise serializers.ValidationError({"arms": "An A/B test has exactly two arms."})
        control, challenger = arms
        if control["key"] != "control" or challenger["key"] == "control":
            raise serializers.ValidationError({"arms": "The first arm's key is 'control', and only the first."})
        if control["holdout"]:
            raise serializers.ValidationError({"arms": "Only the challenger can be a holdout."})
        if control["weight"] + challenger["weight"] != 100:
            raise serializers.ValidationError({"arms": "The two weights must sum to 100."})
        if challenger["holdout"] and data["metric"] != HogFlowABTestMetric.CONVERSION:
            raise serializers.ValidationError(
                {"metric": "A holdout sends nothing to click, so it's judged on the conversion goal."}
            )
        return data


class HogFlowABTestSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="The test's id. Set it as the ab_test step's config.test_id.")
    hog_flow_id = serializers.UUIDField(help_text="The workflow that owns the test.")
    action_id = serializers.CharField(help_text="The ab_test step that runs the test.")
    status = serializers.ChoiceField(
        choices=HogFlowABTestStatus.choices, help_text="draft until the workflow goes live."
    )
    arms = HogFlowABTestArmSerializer(many=True, help_text="The arms in branch edge order.")
    metric = serializers.ChoiceField(choices=HogFlowABTestMetric.choices, help_text="What picks the winner.")
    winner = serializers.CharField(allow_null=True, help_text="The winning arm's key, once the test concludes.")
