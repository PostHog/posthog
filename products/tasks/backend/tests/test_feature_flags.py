import pytest
from unittest.mock import patch

from django.test import override_settings

import posthoganalytics

from posthog.models.team.team import Team
from posthog.models.user import User

from products.tasks.backend.feature_flags import (
    get_model_access_error,
    gitlab_tasks_enabled,
    is_dev_stack_image_bake_enabled,
    is_mcp_exec_skills_enabled,
    posthog_ai_attention_notifications_enabled,
)


class TestIsDevStackImageBakeEnabled:
    @pytest.mark.parametrize("flag_value, expected", [(True, True), (False, False), (None, False)])
    def test_reflects_flag_and_scopes_by_region(self, flag_value, expected):
        with (
            override_settings(DEBUG=False),
            patch("products.tasks.backend.feature_flags.get_instance_region", return_value="US"),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                return_value=flag_value,
            ) as feature_enabled_mock,
        ):
            assert is_dev_stack_image_bake_enabled() is expected

        # The region person property is the flag's release-condition input: dropping it
        # would make a region-scoped condition never match and silently stop all bakes.
        assert feature_enabled_mock.call_args.kwargs["person_properties"] == {"region": "US"}

    def test_fails_closed_on_flag_service_error(self):
        # A flag-service outage must not start a paid Modal bake.
        with (
            override_settings(DEBUG=False),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                side_effect=RuntimeError("flag service failed"),
            ),
        ):
            assert is_dev_stack_image_bake_enabled() is False

    def test_debug_short_circuits_false_without_consulting_the_flag(self):
        # Self-capture re-enables posthoganalytics in local dev, so the DEBUG guard is
        # the only thing keeping a locally seeded flag from starting paid Modal bakes.
        with (
            override_settings(DEBUG=True),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                return_value=True,
            ) as feature_enabled_mock,
        ):
            assert is_dev_stack_image_bake_enabled() is False

        feature_enabled_mock.assert_not_called()


GATED_MODEL_FLAG = "tasks-test-model-gate"


class TestGetModelAccessError:
    # The open-weights models run on the claude harness and are offered to everyone. They
    # were gated while their rollout ran, and a caller whose flags could not be evaluated
    # lost them, so each id is named here.
    @pytest.mark.parametrize(
        "model",
        [
            "claude-sonnet-5",
            "gpt-5.6-luna",
            "deepseek-ai/deepseek-v4-flash-0731",
            "moonshotai/kimi-k3",
            "zai-org/glm-5.3",
            "zai-org/glm-5.3-flash",
            "@cf/zai-org/glm-5.2",
            "",
            None,
        ],
    )
    def test_ungated_model_is_allowed_without_consulting_the_flag(self, model):
        with (
            override_settings(DEBUG=False),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                return_value=False,
            ) as feature_enabled_mock,
        ):
            assert get_model_access_error(model, distinct_id="d-1") is None

        feature_enabled_mock.assert_not_called()

    # No catalog model is behind a rollout right now, so the gate itself is exercised with a
    # stand-in flag instead of with whichever model happens to be mid-rollout.
    def test_gated_model_is_allowed_when_the_flag_is_on(self):
        with (
            override_settings(DEBUG=False),
            patch(
                "products.tasks.backend.feature_flags.get_required_model_flag",
                return_value=GATED_MODEL_FLAG,
            ),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                return_value=True,
            ) as feature_enabled_mock,
        ):
            assert get_model_access_error("moonshotai/kimi-k3", distinct_id="d-1") is None

        assert feature_enabled_mock.call_args.args[0] == GATED_MODEL_FLAG
        assert feature_enabled_mock.call_args.kwargs["distinct_id"] == "d-1"

    @pytest.mark.parametrize(
        "flag_value, distinct_id",
        [(False, "d-1"), (None, "d-1"), (True, None), (True, "")],
    )
    def test_gated_model_is_rejected_without_entitlement(self, flag_value, distinct_id):
        with (
            override_settings(DEBUG=False),
            patch(
                "products.tasks.backend.feature_flags.get_required_model_flag",
                return_value=GATED_MODEL_FLAG,
            ),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                return_value=flag_value,
            ),
        ):
            assert get_model_access_error("moonshotai/kimi-k3", distinct_id=distinct_id) == (
                "'moonshotai/kimi-k3' is not available for your account."
            )

    def test_fails_closed_on_flag_service_error(self):
        # This gate decides spend, so an evaluation outage withholds the preview model
        # rather than opening it to every caller.
        with (
            override_settings(DEBUG=False),
            patch(
                "products.tasks.backend.feature_flags.get_required_model_flag",
                return_value=GATED_MODEL_FLAG,
            ),
            patch(
                "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
                side_effect=RuntimeError("flag service failed"),
            ),
        ):
            assert get_model_access_error("moonshotai/kimi-k3", distinct_id="d-1") is not None


class TestIsMcpExecSkillsEnabled:
    def test_evaluates_for_the_user_and_organization_server_side(self):
        with patch(
            "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
            return_value=True,
        ) as feature_enabled_mock:
            assert is_mcp_exec_skills_enabled("org-1", "user-1") is True

        assert feature_enabled_mock.call_args.args[0] == "mcp-exec-skills"
        kwargs = feature_enabled_mock.call_args.kwargs
        assert kwargs["distinct_id"] == "user-1"
        assert kwargs["groups"] == {"organization": "org-1"}
        assert kwargs["only_evaluate_locally"] is False

    def test_fails_closed_on_flag_service_error(self):
        with patch(
            "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
            side_effect=RuntimeError("flags down"),
        ):
            assert is_mcp_exec_skills_enabled("org-1", "user-1") is False


class TestGitlabTasksEnabled:
    team = Team(organization_id="org-1")

    @pytest.mark.parametrize("distinct_id, actor", [("user-1", "user-1"), ("", "user_7"), (None, "user_7")])
    def test_evaluates_for_the_user_and_organization_server_side(self, distinct_id, actor):
        with patch(
            "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
            return_value=True,
        ) as feature_enabled_mock:
            assert gitlab_tasks_enabled(self.team, User(id=7, distinct_id=distinct_id)) is True

        assert feature_enabled_mock.call_args.args == ("tasks-gitlab", actor)
        kwargs = feature_enabled_mock.call_args.kwargs
        assert kwargs["groups"] == {"organization": "org-1"}
        assert kwargs["only_evaluate_locally"] is False

    def test_fails_closed_on_flag_service_error(self):
        with patch(
            "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
            side_effect=RuntimeError("flags down"),
        ):
            assert gitlab_tasks_enabled(self.team, User(id=7, distinct_id="user-1")) is False


class TestPosthogAiAttentionNotificationsEnabled:
    @pytest.mark.parametrize("email, expected", [("ada@example.com", True), ("ada@example.org", False)])
    def test_local_evaluation_resolves_an_email_targeted_rollout(self, email, expected):
        client = posthoganalytics.Client("test-key", send=False, enable_local_evaluation=False)
        client.feature_flags = [
            {
                "id": 1,
                "key": "posthog-ai-attention-notifications",
                "active": True,
                "filters": {
                    "groups": [
                        {
                            "properties": [
                                {
                                    "key": "email",
                                    "type": "person",
                                    "value": "@example.com",
                                    "operator": "icontains",
                                }
                            ],
                            "rollout_percentage": 100,
                        }
                    ]
                },
            }
        ]

        with patch(
            "products.tasks.backend.feature_flags.posthoganalytics.feature_enabled",
            new=client.feature_enabled,
        ):
            enabled = posthog_ai_attention_notifications_enabled(
                Team(organization_id="org-1"),
                User(id=7, distinct_id="user-1", email=email),
                only_evaluate_locally=True,
            )

        assert enabled is expected
