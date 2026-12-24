from types import SimpleNamespace
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized
from rest_framework.test import APIRequestFactory
from social_django.models import UserSocialAuth

from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.user_integration import UserIntegration

from products.experiments.backend.experiment_service import ExperimentService
from products.experiments.backend.models.experiment import Experiment
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.task_profiles import CLEANUP
from products.feature_flags.backend.models.feature_flag import FeatureFlag


class TestExperimentCleanupPr(APIBaseTest):
    def _make_request(self):
        request = APIRequestFactory().post("/fake")
        request.user = self.user
        return request

    def _running_experiment(self, repository: str | None = None, flag_key: str = "cleanup-test-flag") -> Experiment:
        flag = FeatureFlag.objects.create(
            team=self.team,
            key=flag_key,
            created_by=self.user,
            filters={
                "multivariate": {
                    "variants": [
                        {"key": "control", "rollout_percentage": 0},
                        {"key": "test", "rollout_percentage": 100},
                    ]
                }
            },
        )
        return Experiment.objects.create(
            team=self.team,
            feature_flag=flag,
            name="Cleanup test",
            created_by=self.user,
            start_date=timezone.now(),
            repository=repository,
        )

    @parameterized.expand(
        [
            # (name, open_cleanup_pr, conclusion, expect_task_created, expected_skip_reason)
            ("opted_in", True, "won", True, None),
            ("not_opted_in", False, "won", False, None),
            ("no_conclusion", True, None, False, "no_conclusion"),
        ]
    )
    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_cleanup_pr_fires_only_when_opted_in(
        self,
        _name,
        open_cleanup_pr,
        conclusion,
        expect_task_created,
        expected_skip_reason,
        mock_repository_names,
        mock_create_task,
        mock_report,
    ):
        mock_repository_names.return_value = {"posthog/posthog": "posthog/posthog"}
        task_id = uuid4()
        mock_create_task.return_value = SimpleNamespace(task_id=task_id)
        experiment = self._running_experiment(repository="posthog/posthog")

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion=conclusion,
                open_cleanup_pr=open_cleanup_pr,
                request=self._make_request(),
            )

        experiment.refresh_from_db()
        if expect_task_created:
            mock_create_task.assert_called_once()
            kwargs = mock_create_task.call_args.kwargs
            self.assertEqual(kwargs["profile"], CLEANUP)
            self.assertEqual(kwargs["repository"], "posthog/posthog")
            self.assertTrue(kwargs["create_pr"])
            self.assertEqual(experiment.flag_cleanup_task_id, task_id)
        else:
            mock_create_task.assert_not_called()
            self.assertIsNone(experiment.flag_cleanup_task_id)

        completed_calls = [call for call in mock_report.call_args_list if call.args[1] == "experiment completed"]
        self.assertEqual(len(completed_calls), 1)
        completed_metadata = completed_calls[0].args[2]
        self.assertEqual(completed_metadata["open_cleanup_pr"], open_cleanup_pr)
        self.assertEqual(completed_metadata["cleanup_task_attempted"], expect_task_created)
        self.assertEqual(completed_metadata["cleanup_skip_reason"], expected_skip_reason)

        requested_calls = [
            call for call in mock_report.call_args_list if call.args[1] == "experiment cleanup pr requested"
        ]
        if expect_task_created:
            self.assertEqual(len(requested_calls), 1)
            requested_metadata = requested_calls[0].args[2]
            self.assertEqual(requested_metadata["repository_source"], "explicit")
            self.assertEqual(requested_metadata["conclusion"], "won")
            self.assertTrue(requested_metadata["confident"])
            self.assertEqual(completed_metadata["cleanup_repository_source"], "explicit")
        else:
            self.assertEqual(requested_calls, [])

    @parameterized.expand(
        [
            # (name, experiment_repository, team_default, cached_repos, expected_repository or None for skip)
            (
                "explicit_field_wins",
                "acme/monorepo",
                None,
                {"acme/monorepo": "acme/monorepo", "acme/web": "acme/web"},
                "acme/monorepo",
            ),
            ("explicit_case_insensitive", "acme/monorepo", None, {"acme/monorepo": "Acme/Monorepo"}, "Acme/Monorepo"),
            ("explicit_not_in_installation_skips", "evil/other", None, {"acme/web": "acme/web"}, None),
            ("single_cached_repo", None, None, {"acme/web": "acme/web"}, "acme/web"),
            ("multiple_repos_skips", None, None, {"acme/web": "acme/web", "acme/api": "acme/api"}, None),
            ("no_github_integration", None, None, None, None),
            ("explicit_but_no_integration_skips", "acme/monorepo", None, None, None),
            (
                "team_default_resolves_multi_repo",
                None,
                "acme/api",
                {"acme/web": "acme/web", "acme/api": "acme/api"},
                "acme/api",
            ),
            (
                "explicit_beats_team_default",
                "acme/web",
                "acme/api",
                {"acme/web": "acme/web", "acme/api": "acme/api"},
                "acme/web",
            ),
            (
                "stale_explicit_does_not_fall_to_team_default",
                "gone/repo",
                "acme/api",
                {"acme/web": "acme/web", "acme/api": "acme/api"},
                None,
            ),
            (
                "stale_team_default_falls_through_to_single_repo",
                None,
                "gone/repo",
                {"acme/web": "acme/web"},
                "acme/web",
            ),
            (
                "stale_team_default_multi_repo_skips",
                None,
                "gone/repo",
                {"acme/web": "acme/web", "acme/api": "acme/api"},
                None,
            ),
        ]
    )
    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_cleanup_repository_resolution(
        self,
        _name,
        experiment_repository,
        team_default,
        cached_repos,
        expected_repository,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = cached_repos
        mock_create_task.return_value = SimpleNamespace(task_id=uuid4())
        if team_default:
            config = get_or_create_team_extension(self.team, TeamExperimentsConfig)
            config.flag_cleanup_repository = team_default
            config.save()
        experiment = self._running_experiment(repository=experiment_repository)

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                request=self._make_request(),
            )

        experiment.refresh_from_db()
        if expected_repository is None:
            mock_create_task.assert_not_called()
            self.assertIsNone(experiment.flag_cleanup_task_id)
        else:
            self.assertEqual(mock_create_task.call_args.kwargs["repository"], expected_repository)
            self.assertIsNotNone(experiment.flag_cleanup_task_id)

    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_repository_picked_at_end_time_targets_the_task(
        self,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        # Several cached repos would otherwise be ambiguous and skip the cleanup — the
        # repository picked in the end request must resolve it.
        mock_repository_names.return_value = {"acme/web": "acme/web", "acme/api": "acme/api"}
        mock_create_task.return_value = SimpleNamespace(task_id=uuid4())
        experiment = self._running_experiment()

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                repository="acme/api",
                request=self._make_request(),
            )

        experiment.refresh_from_db()
        self.assertEqual(mock_create_task.call_args.kwargs["repository"], "acme/api")
        self.assertEqual(experiment.repository, "acme/api")

    @parameterized.expand(
        [
            # (name, social_auth_login, team_integration_login, expected_assign_command or None)
            ("own_github_login", "octo-dev", None, "gh pr edit --add-assignee octo-dev"),
            ("no_github_login", None, None, None),
            ("only_team_integration_login", None, "installer-dev", None),
            ("malformed_login", "octo-dev; rm -rf /", None, None),
        ]
    )
    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_cleanup_pr_is_assigned_to_the_user_who_ended_the_experiment(
        self,
        _name,
        social_auth_login,
        team_integration_login,
        expected_assign_command,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = {"posthog/posthog": "posthog/posthog"}
        mock_create_task.return_value = SimpleNamespace(task_id=uuid4())
        if social_auth_login:
            UserSocialAuth.objects.create(
                user=self.user, provider="github", uid="12345", extra_data={"login": social_auth_login}
            )
        if team_integration_login:
            Integration.objects.create(
                team=self.team,
                kind="github",
                integration_id="inst-1",
                config={"connecting_user_github_login": team_integration_login},
                sensitive_config={},
                created_by=self.user,
            )
        experiment = self._running_experiment(repository="posthog/posthog")

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                request=self._make_request(),
            )

        description = mock_create_task.call_args.kwargs["description"]
        if expected_assign_command:
            self.assertIn(expected_assign_command, description)
        else:
            self.assertNotIn("--add-assignee", description)

    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_shipping_a_variant_keeps_it_in_the_cleanup_pr(
        self,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = {"posthog/posthog": "posthog/posthog"}
        mock_create_task.return_value = SimpleNamespace(task_id=uuid4())
        experiment = self._running_experiment(repository="posthog/posthog")
        experiment.feature_flag.filters = {
            "groups": [{"properties": [], "rollout_percentage": 100}],
            "multivariate": {
                "variants": [
                    {"key": "control", "rollout_percentage": 50},
                    {"key": "test", "rollout_percentage": 50},
                ]
            },
        }
        experiment.feature_flag.save()

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).ship_variant(
                experiment,
                "test",
                conclusion="inconclusive",
                open_cleanup_pr=True,
                request=self._make_request(),
            )

        description = mock_create_task.call_args.kwargs["description"]
        self.assertIn('- Keep the code path for variant "test".', description)
        self.assertIn('- Remove the code paths for variant(s): "control".', description)

    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_repository_outside_the_installation_skips_and_is_not_persisted(
        self,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = {"acme/web": "acme/web", "acme/api": "acme/api"}
        experiment = self._running_experiment()

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                repository="evil/other",
                request=self._make_request(),
            )

        experiment.refresh_from_db()
        mock_create_task.assert_not_called()
        self.assertIsNone(experiment.repository)

    @parameterized.expand(
        [
            # (name, picked_repository, expect_default_saved)
            ("valid_pick_becomes_team_default", "acme/api", True),
            ("invalid_pick_does_not_become_team_default", "evil/other", False),
        ]
    )
    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch("products.experiments.backend.experiment_service.tasks_facade.create_and_run_task")
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_set_repository_as_team_default(
        self,
        _name,
        picked_repository,
        expect_default_saved,
        mock_repository_names,
        mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = {"acme/web": "acme/web", "acme/api": "acme/api"}
        mock_create_task.return_value = SimpleNamespace(task_id=uuid4())
        experiment = self._running_experiment()
        service = ExperimentService(team=self.team, user=self.user)

        with self.captureOnCommitCallbacks(execute=True):
            service.end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                repository=picked_repository,
                set_repository_as_team_default=True,
                request=self._make_request(),
            )

        config = get_or_create_team_extension(self.team, TeamExperimentsConfig)
        if expect_default_saved:
            self.assertEqual(config.flag_cleanup_repository, picked_repository)
            # A later experiment with no repository of its own now resolves to the default.
            other = self._running_experiment(flag_key="cleanup-default-second-flag")
            target = service.get_cleanup_repository_target(other)
            self.assertEqual(target["repository"], picked_repository)
            self.assertEqual(target["source"], "team_default")
        else:
            self.assertIsNone(config.flag_cleanup_repository)
            mock_create_task.assert_not_called()

    @patch("products.experiments.backend.experiment_service.report_user_action")
    @patch(
        "products.experiments.backend.experiment_service.tasks_facade.create_and_run_task",
        side_effect=Exception("sandbox unavailable"),
    )
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_team_default_not_saved_when_task_creation_fails(
        self,
        mock_repository_names,
        _mock_create_task,
        _mock_report,
    ):
        mock_repository_names.return_value = {"acme/web": "acme/web", "acme/api": "acme/api"}
        experiment = self._running_experiment()

        with self.captureOnCommitCallbacks(execute=True):
            ExperimentService(team=self.team, user=self.user).end_experiment(
                experiment,
                conclusion="won",
                open_cleanup_pr=True,
                repository="acme/api",
                set_repository_as_team_default=True,
                request=self._make_request(),
            )

        config = get_or_create_team_extension(self.team, TeamExperimentsConfig)
        self.assertIsNone(config.flag_cleanup_repository)

    def test_cleanup_target_never_uses_personal_github_connections(self):
        # The team has no GitHub integration, but an org owner has a personal connection with
        # cached repos. The resolver's owner fallback must not surface those repo names to
        # experiment viewers, nor be used as a cleanup target.
        membership = OrganizationMembership.objects.get(user=self.user, organization=self.organization)
        membership.level = OrganizationMembership.Level.OWNER
        membership.save()
        UserIntegration.objects.create(
            user=self.user,
            kind=UserIntegration.IntegrationKind.GITHUB,
            config={"account": {"name": "someone", "type": "User"}},
            repository_cache=[{"id": 1, "name": "private-repo", "full_name": "someone/private-repo"}],
            repository_cache_updated_at=timezone.now(),
        )
        experiment = self._running_experiment()

        target = ExperimentService(team=self.team, user=self.user).get_cleanup_repository_target(experiment)

        self.assertEqual(target, {"repository": None, "source": "no_integration", "candidates": []})


class TestExperimentsConfigFlagCleanupRepository(APIBaseTest):
    @parameterized.expand(
        [
            # (name, submitted, expected_status, expected_stored)
            ("valid_repo_stored_lowercased", "posthog/POSTHOG", 200, "posthog/posthog"),
            ("repo_outside_installation", "other/repo", 400, "posthog/existing"),
            ("malformed_repo", "not-a-repo", 400, "posthog/existing"),
            ("null_clears", None, 200, None),
            ("empty_string_clears", "", 200, None),
        ]
    )
    @patch("products.tasks.backend.facade.repo_selection.team_repository_names")
    def test_flag_cleanup_repository_validation(
        self, _name, submitted, expected_status, expected_stored, mock_repository_names
    ):
        mock_repository_names.return_value = {"posthog/posthog": "PostHog/posthog"}
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        config = get_or_create_team_extension(self.team, TeamExperimentsConfig)
        config.flag_cleanup_repository = "posthog/existing"
        config.save()

        response = self.client.patch(
            f"/api/environments/{self.team.id}/experiments_config/",
            {"flag_cleanup_repository": submitted},
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        config.refresh_from_db()
        self.assertEqual(config.flag_cleanup_repository, expected_stored)
        if expected_status == 200:
            self.assertEqual(response.json()["flag_cleanup_repository"], expected_stored)
