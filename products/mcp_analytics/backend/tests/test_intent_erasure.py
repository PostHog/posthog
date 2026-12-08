from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized

from posthog.clickhouse.client import sync_execute
from posthog.dags.tests.conftest import isolated_clickhouse_cluster
from posthog.models.scoping import team_scope
from posthog.models.team.team import Team

from products.mcp_analytics.backend import intent_erasure
from products.mcp_analytics.backend.facade.api import complete_intent_erasure, prepare_intent_erasure
from products.mcp_analytics.backend.facade.clickhouse_schema import MCP_INTENT_ASSIGNMENTS_DATA_TABLE
from products.mcp_analytics.backend.facade.contracts import (
    IntentErasure,
    IntentErasurePending,
    IntentInvalidationConflict,
)
from products.mcp_analytics.backend.intent_topics.invalidation import (
    IntentWritesFrozen,
    admit_writer,
    freeze_writes,
    has_pending_registered_writers,
    locked_fill,
    snapshot_barrier,
)
from products.mcp_analytics.backend.models import (
    MCPIntentClusteringRun,
    MCPIntentClusterSnapshot,
    MCPIntentEmbeddingCache,
    MCPIntentErasure,
    MCPIntentWriteBarrier,
    MCPSession,
)
from products.mcp_analytics.backend.tests.test_intent_assignments_table import _insert_assignment


class TestMCPIntentErasure(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.cluster = self.enterContext(isolated_clickhouse_cluster())
        self.sibling = Team.objects.create(organization=self.organization, parent_team=self.team)
        self.other = Team.objects.create(organization=self.organization)
        # ClickHouse is not rolled back with Postgres, so rows from other tests or runs can share these team ids.
        team_ids = (self.team.pk, self.sibling.pk, self.other.pk)
        self._delete_assignments(*team_ids)
        self.addCleanup(self._delete_assignments, *team_ids)
        self.drain_error: Exception | None = None

        def drained(*, erasure: IntentErasure, cluster: object) -> None:
            if self.drain_error is not None:
                raise self.drain_error

        self.enterContext(patch.object(intent_erasure, "get_cluster", return_value=self.cluster))

        def nothing_to_purge(*, erasure: IntentErasure, cluster: object) -> None:
            pass

        # Upper stack layers register real providers. Clearing them means each test sees only what it registers.
        self.enterContext(
            patch.dict(
                intent_erasure._PROVIDERS,
                {"writers_drained": drained, "storage_purge": nothing_to_purge, "rollups_purge": nothing_to_purge},
                clear=True,
            )
        )

    def _prepare(self, token: UUID, *, team: Team | None = None, scope: str = "original") -> IntentErasure:
        return prepare_intent_erasure(
            source_team_id=(team or self.sibling).pk,
            invalidation_id=token,
            scope_fingerprint=scope,
        )

    def _admit(self, team: Team) -> None:
        admit_writer(team, kind="legacy", run_id=f"test/{uuid4()}")

    def _delete_assignments(self, *team_ids: int) -> None:
        sync_execute(
            f"ALTER TABLE {MCP_INTENT_ASSIGNMENTS_DATA_TABLE} DELETE WHERE team_id IN %(team_ids)s "
            "SETTINGS mutations_sync = 2",
            {"team_ids": team_ids},
        )

    def _assignment_teams(self) -> set[int]:
        rows = sync_execute(
            f"SELECT DISTINCT team_id FROM {MCP_INTENT_ASSIGNMENTS_DATA_TABLE} WHERE team_id IN %(team_ids)s",
            {"team_ids": (self.team.pk, self.sibling.pk, self.other.pk)},
        )
        return {team_id for (team_id,) in rows}

    def _providers(
        self, calls: list[str], *, purge: bool = True
    ) -> dict[intent_erasure.ProviderKind, intent_erasure.Provider]:
        def drained(*, erasure: IntentErasure, cluster: object) -> None:
            calls.append("drain")

        def purge_storage(*, erasure: IntentErasure, cluster: object) -> None:
            calls.append("storage")
            if purge:
                self._delete_assignments(*erasure.source_team_ids)

        def purge_rollups(*, erasure: IntentErasure, cluster: object) -> None:
            calls.append("rollups")

        return {"writers_drained": drained, "storage_purge": purge_storage, "rollups_purge": purge_rollups}

    def test_complete_drains_then_purges_every_environment_and_reopens_with_a_retained_generation(self) -> None:
        for team in (self.team, self.sibling, self.other):
            _insert_assignment(team.pk, "a" * 64, "topic", intent_text="copied text")
        calls: list[str] = []
        with patch.dict(intent_erasure._PROVIDERS, self._providers(calls)):
            erasure = self._prepare(uuid4())
            assert erasure.source_team_ids == (self.team.pk, self.sibling.pk)
            for team in (self.team, self.sibling):
                with self.assertRaises(IntentWritesFrozen):
                    self._admit(team)
            complete_intent_erasure(erasure=erasure)

        assert calls == ["drain", "drain", "storage", "rollups"]
        assert self._assignment_teams() == {self.other.pk}
        for team in (self.team, self.sibling):
            self._admit(team)
        with team_scope(self.team.pk):
            assert MCPIntentWriteBarrier.objects.get(team=self.team).generation == 1

    def test_provider_that_reports_success_cannot_reopen_while_copies_remain(self) -> None:
        _insert_assignment(self.sibling.pk, "a" * 64, "topic")
        calls: list[str] = []
        with patch.dict(intent_erasure._PROVIDERS, self._providers(calls, purge=False)):
            erasure = self._prepare(uuid4())
            with self.assertRaisesMessage(IntentErasurePending, "survived the purge"):
                complete_intent_erasure(erasure=erasure)
        assert self._assignment_teams() == {self.sibling.pk}
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)
        with team_scope(self.team.pk):
            assert MCPIntentErasure.objects.get(team=self.team).completed_at is None

    def test_deleted_team_copies_stay_pending_until_purged(self) -> None:
        # self.other is the newest team, so this id has no Team row.
        gone = self.other.pk + 1000
        self.addCleanup(self._delete_assignments, gone)
        _insert_assignment(gone, "a" * 64, "topic", intent_text="copied text")
        _insert_assignment(self.other.pk, "a" * 64, "topic", intent_text="live project text")
        stale = IntentErasure(project_id=gone, invalidation_id=uuid4(), source_team_ids=(gone, self.other.pk))
        with self.assertRaisesMessage(IntentInvalidationConflict, "still exists"):
            complete_intent_erasure(erasure=stale)
        assert self.other.pk in self._assignment_teams()
        erasure = IntentErasure(project_id=gone, invalidation_id=uuid4(), source_team_ids=(gone,))
        with self.assertRaisesMessage(IntentErasurePending, "survived the purge"):
            complete_intent_erasure(erasure=erasure)
        with patch.dict(intent_erasure._PROVIDERS, self._providers([])):
            complete_intent_erasure(erasure=erasure)
        assert not sync_execute(
            f"SELECT 1 FROM {MCP_INTENT_ASSIGNMENTS_DATA_TABLE} WHERE team_id = %(team_id)s", {"team_id": gone}
        )

    def test_missing_writer_drain_proof_keeps_an_empty_project_frozen(self) -> None:
        with (
            patch.dict(intent_erasure._PROVIDERS, clear=True),
            self.assertRaisesMessage(IntentErasurePending, "drain cannot be proved"),
        ):
            self._prepare(uuid4())
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)

    @parameterized.expand([("storage_purge",), ("rollups_purge",)])
    def test_missing_purge_provider_keeps_an_empty_project_frozen(self, kind: intent_erasure.ProviderKind) -> None:
        erasure = self._prepare(uuid4())
        with patch.dict(intent_erasure._PROVIDERS), self.assertRaisesMessage(IntentErasurePending, "cannot purge"):
            del intent_erasure._PROVIDERS[kind]
            complete_intent_erasure(erasure=erasure)
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)

    def test_retry_after_the_source_environment_is_deleted_resumes_the_project_erasure(self) -> None:
        token = uuid4()
        erasure = self._prepare(token)
        sibling_id = self.sibling.pk
        self.sibling.delete()
        retried = prepare_intent_erasure(source_team_id=sibling_id, invalidation_id=token, scope_fingerprint="original")
        assert retried == erasure
        complete_intent_erasure(erasure=retried)
        self._admit(self.team)

    def test_admitted_writer_is_pending_for_a_later_erasure(self) -> None:
        token = uuid4()
        admit_writer(self.sibling, kind="legacy", run_id="example-writer")
        freeze_writes(self.sibling, invalidation_id=token)
        assert has_pending_registered_writers(self.team, invalidation_id=token)

    def test_unfinished_writer_keeps_erasure_pending_when_the_drain_provider_misses_it(self) -> None:
        run = admit_writer(self.sibling, kind="legacy", run_id="example-writer")
        erasure = self._prepare(uuid4())
        with self.assertRaisesMessage(IntentErasurePending, "has not finished"):
            complete_intent_erasure(erasure=erasure)
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)
        with team_scope(self.team.pk):
            MCPIntentClusteringRun.objects.filter(pk=run.pk).update(writer_completed_at=timezone.now())
        complete_intent_erasure(erasure=erasure)

    def test_stale_fill_is_rejected_after_an_erasure_froze_and_reopened_the_project(self) -> None:
        with (
            self.assertRaisesMessage(IntentWritesFrozen, "different project"),
            locked_fill(self.sibling, snapshot_barrier(self.other)),
        ):
            self.fail("published a fill with another project's snapshot")
        stale = snapshot_barrier(self.sibling)
        erasure = self._prepare(uuid4())
        complete_intent_erasure(erasure=erasure)
        with self.assertRaises(IntentWritesFrozen), locked_fill(self.sibling, stale):
            self.fail("published a result computed before the erasure")
        with locked_fill(self.sibling, snapshot_barrier(self.sibling)):
            pass

    def test_retry_keeps_source_proof_required_when_copies_disappear_after_failed_drain(self) -> None:
        token = uuid4()
        _insert_assignment(self.team.pk, "a" * 64, "topic")
        self.drain_error = IntentErasurePending("writers still running")
        with self.assertRaises(IntentErasurePending):
            self._prepare(token)
        self.drain_error = None
        self._delete_assignments(self.team.pk)
        erasure = self._prepare(token)
        assert erasure.verify_sources
        assert not erasure.completed

    @parameterized.expand([("project",), ("environment",)])
    def test_delayed_fill_is_rejected_for_a_deleted_team(self, deleted: str) -> None:
        project = Team.objects.create(organization=self.organization)
        doomed = (
            project
            if deleted == "project"
            else Team.objects.create(organization=self.organization, parent_team=project)
        )
        stale = snapshot_barrier(doomed)
        Team.objects.filter(pk=doomed.pk).delete()
        with self.assertRaisesMessage(IntentWritesFrozen, "deleted"), locked_fill(doomed, stale):
            self.fail("published a fill for a deleted team")
        if deleted == "project":
            assert not MCPIntentWriteBarrier.objects.unscoped().filter(team_id=project.pk).exists()

    def test_copy_saved_by_a_writer_finishing_during_drain_requires_source_verification(self) -> None:
        def drained_after_a_late_write(*, erasure: IntentErasure, cluster: object) -> None:
            _insert_assignment(self.team.pk, "a" * 64, "topic", intent_text="late copy")

        with patch.dict(intent_erasure._PROVIDERS, {"writers_drained": drained_after_a_late_write}):
            erasure = self._prepare(uuid4())
        assert erasure.verify_sources

    def test_changed_request_scope_cannot_take_over_a_failed_erasure(self) -> None:
        token = uuid4()
        _insert_assignment(self.team.pk, "a" * 64, "topic")
        self.drain_error = IntentErasurePending("writers still running")
        with self.assertRaises(IntentErasurePending):
            self._prepare(token)
        with self.assertRaisesMessage(IntentInvalidationConflict, "scope changed"):
            self._prepare(token, scope="different")
        with self.assertRaisesMessage(ValueError, "scope_fingerprint"):
            self._prepare(token, scope="")
        with self.assertRaisesMessage(IntentInvalidationConflict, "Another intent erasure"):
            self._prepare(uuid4())

    @parameterized.expand([("session",), ("snapshot",), ("snapshot_error",), ("embedding_cache",)])
    def test_legacy_intent_stores_keep_erasure_frozen_until_their_writers_and_copies_are_handled(
        self, store: str
    ) -> None:
        with team_scope(self.team.pk):
            if store == "session":
                MCPSession.objects.create(team=self.team, session_id="example-session", intent="list example flags")
            elif store == "snapshot":
                MCPIntentClusterSnapshot.objects.create(
                    team=self.team, clusters={"clusters": [{"label": "example flags"}]}
                )
            elif store == "snapshot_error":
                MCPIntentClusterSnapshot.objects.create(team=self.team, error_message="rejected: list example flags")
            else:
                MCPIntentEmbeddingCache.objects.create(
                    team=self.team, content_hash="a" * 64, model="example", embedding=b"example"
                )
        erasure = self._prepare(uuid4())
        with self.assertRaisesMessage(IntentErasurePending, "survived the purge"):
            complete_intent_erasure(erasure=erasure)
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)

    def test_sessions_without_copied_intent_text_are_not_derived_state(self) -> None:
        with team_scope(self.team.pk):
            MCPSession.objects.create(team=self.team, session_id="example-session", intent=None)
            MCPIntentClusterSnapshot.objects.create(team=self.team)
        erasure = self._prepare(uuid4())
        complete_intent_erasure(erasure=erasure)
        self._admit(self.sibling)

    def test_late_state_at_completion_persists_source_proof_requirement_after_rollback(self) -> None:
        token = uuid4()
        erasure = self._prepare(token)
        assert not erasure.verify_sources
        _insert_assignment(self.team.pk, "a" * 64, "late")
        with self.assertRaises(IntentErasurePending):
            complete_intent_erasure(erasure=erasure)
        self._delete_assignments(self.team.pk)
        with self.assertRaisesMessage(IntentInvalidationConflict, "verify source deletion"):
            complete_intent_erasure(erasure=erasure)
        assert self._prepare(token).verify_sources
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)

    def test_sibling_retries_share_the_operation_and_completed_retries_do_not_reopen_a_new_freeze(self) -> None:
        token = uuid4()
        erasure = self._prepare(token)
        assert self._prepare(token, team=self.team) == erasure
        complete_intent_erasure(erasure=erasure)
        assert self._prepare(token).completed
        replacement = self._prepare(uuid4())
        complete_intent_erasure(erasure=erasure)
        with team_scope(self.team.pk):
            assert MCPIntentWriteBarrier.objects.get(team=self.team).invalidation_id == replacement.invalidation_id
        with self.assertRaises(IntentWritesFrozen):
            self._admit(self.sibling)
