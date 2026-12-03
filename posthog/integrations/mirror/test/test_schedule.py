from contextlib import nullcontext
from typing import Any

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.db import OperationalError, transaction
from django.test import override_settings

import structlog
from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.integrations import IntegrationManager, IntegrationPatch, rollout
from posthog.integrations.mirror.schedule import _enqueue
from posthog.integrations.mirror.tasks import mirror_integration_row
from posthog.models import Team
from posthog.models.integration import Integration
from posthog.tasks.integrations import delete_ses_identity_if_unused

URL = "http://credentials-service.test"
SECRET = "fake-secret-value-never-logged"


def _enqueue_failures(kind: str) -> float:
    return REGISTRY.get_sample_value("integrations_mirror_enqueue_failures_total", {"kind": kind}) or 0.0


@override_settings(CREDENTIALS_SERVICE_URL=URL)
class TestScheduleMirror(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        rollout.reset_caches()
        self.addCleanup(rollout.reset_caches)
        self.kinds: frozenset[str] = frozenset({rollout.ALL_KINDS})
        flag_patch = patch.object(rollout, "_evaluate_and_cache", side_effect=lambda team: self.kinds)
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        self.enqueued: list[dict[str, Any]] = []
        broker_patch = patch.object(
            mirror_integration_row, "apply_async", side_effect=lambda kwargs: self.enqueued.append(kwargs)
        )
        broker_patch.start()
        self.addCleanup(broker_patch.stop)

    def _create(self, team: Team | None = None, **fields: Any) -> Integration:
        with self.captureOnCommitCallbacks(execute=True):
            row = Integration.objects.create(
                team=team or self.team, **{"kind": "slack", "sensitive_config": {"access_token": SECRET}, **fields}
            )
        self.enqueued.clear()
        return row

    def _sent(self) -> list[tuple[int, str, int, bool]]:
        return [(job["team_id"], job["kind"], job["legacy_id"], job["deleted"]) for job in self.enqueued]

    def test_create_enqueues_ids_only(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            row = Integration.objects.create(team=self.team, kind="slack", sensitive_config={"access_token": SECRET})

        [job] = self.enqueued
        assert set(job) == {"team_id", "kind", "legacy_id", "deleted", "committed_at"}
        assert self._sent() == [(self.team.id, "slack", row.id, False)]
        assert job["committed_at"].endswith("+00:00")

    @parameterized.expand(
        [
            ("full_save", None, True),
            ("config", ["config"], True),
            ("cache_and_errors", ["repository_cache", "errors"], True),
            ("repository_cache", ["repository_cache"], False),
            ("repository_cache_updated_at", ["repository_cache_updated_at"], False),
            ("both_cache_columns", ["repository_cache", "repository_cache_updated_at"], False),
        ]
    )
    def test_update_enqueues_unless_only_the_repository_cache_changes(
        self, _name: str, update_fields: list[str] | None, enqueued: bool
    ) -> None:
        row = self._create()
        row.config = {"team": "Example"}
        row.errors = "x"
        row.repository_cache = [{"name": "repo"}]

        with self.captureOnCommitCallbacks(execute=True):
            row.save(update_fields=update_fields)

        assert self._sent() == ([(self.team.id, "slack", row.id, False)] if enqueued else [])

    def test_delete_enqueues_a_delete(self) -> None:
        row = self._create()
        legacy_id = row.id

        with self.captureOnCommitCallbacks(execute=True):
            row.delete()

        assert self._sent() == [(self.team.id, "slack", legacy_id, True)]

    def test_update_by_external_id_enqueues_each_changed_row(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        changed = [self._create(kind="github", integration_id="gh-1", config={"a": 0})]
        changed.append(self._create(team=other_team, kind="github", integration_id="gh-1", config={"a": 0}))
        self._create(
            kind="github",
            integration_id="gh-1",
            config={"a": 1},
            team=Team.objects.create(organization=self.organization),
        )
        self._create(kind="github", integration_id="gh-2", config={"a": 0})

        with self.captureOnCommitCallbacks(execute=True):
            count = IntegrationManager.github.oauth.update_by_external_id(
                "gh-1", IntegrationPatch(config_patch={"a": 1})
            )

        assert count == 2
        assert sorted(self._sent()) == sorted((row.team_id, "github", row.id, False) for row in changed)

    def test_update_by_external_id_looks_up_the_flag_once_for_all_teams(self) -> None:
        teams = [Team.objects.create(organization=self.organization, name=f"Team {index}") for index in range(3)]
        for team in teams:
            self._create(team=team, kind="github", integration_id="gh-1", config={"a": 0})

        with self.captureOnCommitCallbacks() as callbacks:
            IntegrationManager.github.oauth.update_by_external_id("gh-1", IntegrationPatch(config_patch={"a": 1}))
        mirror_callbacks = [callback for callback in callbacks if getattr(callback, "func", None) is _enqueue]
        with self.assertNumQueries(1):
            for callback in mirror_callbacks:
                callback()

        assert len(mirror_callbacks) == 1
        assert len(self.enqueued) == 3

    @parameterized.expand(
        [
            ("flag_off", frozenset(), False),
            ("other_kind", frozenset({"github"}), False),
            ("this_kind", frozenset({"slack"}), True),
            ("all_kinds", frozenset({rollout.ALL_KINDS}), True),
        ]
    )
    def test_enqueues_only_when_the_flag_covers_the_kind(
        self, _name: str, kinds: frozenset[str], enqueued: bool
    ) -> None:
        self.kinds = kinds

        with self.captureOnCommitCallbacks(execute=True):
            row = Integration.objects.create(team=self.team, kind="slack")

        assert self._sent() == ([(self.team.id, "slack", row.id, False)] if enqueued else [])

    @parameterized.expand([("flag_off",), ("flag_lookup_fails",)])
    def test_delete_enqueues_whatever_the_flag_says(self, name: str) -> None:
        row = self._create()
        legacy_id = row.id
        self.kinds = frozenset()

        with (
            patch.object(rollout, "_load_teams", side_effect=OperationalError("connection lost"))
            if name == "flag_lookup_fails"
            else nullcontext(),
            self.captureOnCommitCallbacks(execute=True),
        ):
            row.delete()

        assert self._sent() == [(self.team.id, "slack", legacy_id, True)]

    def test_rollback_enqueues_nothing(self) -> None:
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            try:
                with transaction.atomic():
                    Integration.objects.create(team=self.team, kind="slack")
                    raise RuntimeError("roll back")
            except RuntimeError:
                pass

        assert callbacks == []
        assert self.enqueued == []

    def test_team_delete_enqueues_a_delete_for_each_row_with_the_flag_off(self) -> None:
        team = Team.objects.create(organization=self.organization, name="Doomed")
        legacy_ids = [self._create(team=team).id, self._create(team=team, kind="github").id]
        self.kinds = frozenset()
        team_id = team.id

        with self.captureOnCommitCallbacks(execute=True):
            team.delete()

        assert sorted(self._sent()) == sorted(
            [(team_id, "slack", legacy_ids[0], True), (team_id, "github", legacy_ids[1], True)]
        )

    def test_team_delete_enqueues_the_mirror_deletes_when_an_earlier_callback_fails(self) -> None:
        team = Team.objects.create(organization=self.organization, name="Doomed")
        email = self._create(team=team, kind="email", config={"provider": "ses", "domain": "example.com"})
        slack = self._create(team=team)
        team_id = team.id

        with (
            patch.object(delete_ses_identity_if_unused, "delay", side_effect=ConnectionError("broker down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            team.delete()

        assert sorted(self._sent()) == sorted([(team_id, "email", email.id, True), (team_id, "slack", slack.id, True)])

    def test_empty_service_url_enqueues_nothing(self) -> None:
        with override_settings(CREDENTIALS_SERVICE_URL=""), self.captureOnCommitCallbacks(execute=True):
            row = Integration.objects.create(team=self.team, kind="slack")
            row.delete()

        assert self.enqueued == []

    @parameterized.expand(
        [
            ("broker", "apply_async", ConnectionError("broker down")),
            ("flag_check", "_load_teams", OperationalError("connection lost")),
        ]
    )
    def test_enqueue_failure_is_counted_and_logged_without_breaking_the_write(
        self, _name: str, target: str, error: Exception
    ) -> None:
        owner = mirror_integration_row if target == "apply_async" else rollout
        before = _enqueue_failures("slack")

        with (
            patch.object(owner, target, side_effect=error),
            structlog.testing.capture_logs() as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            row = Integration.objects.create(team=self.team, kind="slack", sensitive_config={"access_token": SECRET})

        assert Integration.objects.filter(id=row.id).exists()
        assert _enqueue_failures("slack") == before + 1
        [log] = [entry for entry in logs if entry["event"] == "integration_mirror_enqueue_failed"]
        assert log["legacy_id"] == row.id
        assert log["error_type"] == type(error).__name__
        assert SECRET not in repr(logs)
