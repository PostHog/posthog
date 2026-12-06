from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import exceptions, serializers

from posthog.dataclasses import frozen
from posthog.models import OrganizationDomain, OrganizationMembership, Team
from posthog.models.file_system.file_system import FileSystem

from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.models import SignalReport, SignalScoutConfig, SignalScoutRun
from products.signals.backend.spaces import documents, logic, membership, scout_api
from products.signals.backend.spaces.contracts import GoalDraft, NoSpace, OpenSpec, SpecChanges, SpecProposer
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport, SignalSpaceSpec

_SKILL = "signals-scout-checkout"

_OPERATIONS: list[tuple[str, Callable[[SignalScoutRun], Any]]] = [
    ("get", lambda run: scout_api.get_run_space(run)),
    ("update", lambda run: scout_api.update_run_space(run, description="From cart to receipt.")),
    ("context", lambda run: scout_api.replace_run_space_context(run, markdown="## Learned", base_version=1)),
    ("reports", lambda run: scout_api.add_run_space_reports(run, report_ids=[uuid4()])),
    (
        "propose_spec",
        lambda run: scout_api.propose_run_space_spec(run, title="Retry", body_markdown="", evidence_report_ids=[]),
    ),
    ("update_spec", lambda run: scout_api.update_run_space_spec(run, uuid4(), body_markdown="", base_version=1)),
]
_WRITES = [operation for operation in _OPERATIONS if operation[0] != "get"]


@frozen
class _StoredSpace:
    """What a refused write must leave unchanged: the description and how many goals, reports and specs exist."""

    description: str
    goals: int
    reports: int
    specs: int


class TestScoutSpaceAPI(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.space = logic.create_space(team=self.team, user=self.user, name="Checkout")
        self.scout = self._scout(_SKILL, space=self.space)
        self.scout_run = self._run(self.scout)

    def _scout(self, skill_name: str, *, space: SignalSpace | None) -> SignalScoutConfig:
        return SignalScoutConfig.objects.for_team(self.team.id).create(
            team=self.team, skill_name=skill_name, space=space
        )

    def _run(self, config: SignalScoutConfig) -> SignalScoutRun:
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        task = Task.objects.create(
            team=self.team,
            title="scout run",
            description="scout run",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            created_by=self.user,
        )
        return SignalScoutRun.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=TaskRun.objects.create(task=task, team=self.team),
            scout_config=config,
            skill_name=config.skill_name,
            skill_version=1,
            metadata={"space_id": str(config.space_id), "space_dry_run": not config.emit} if config.space_id else {},
        )

    def _stored_space(self) -> _StoredSpace:
        return _StoredSpace(
            description=SignalSpace.all_teams.get(pk=self.space.pk).description,
            goals=SignalSpaceGoal.all_teams.filter(space_id=self.space.pk).count(),
            reports=SignalSpaceReport.all_teams.filter(space_id=self.space.pk).count(),
            specs=SignalSpaceSpec.all_teams.filter(space_id=self.space.pk).count(),
        )

    def _report(self, team: Team | None = None) -> SignalReport:
        return SignalReport.objects.create(
            team=team or self.team, status=SignalReport.Status.READY, title="Card declines", summary="Declines rose."
        )

    @parameterized.expand(_OPERATIONS)
    def test_every_operation_refuses_a_scout_in_no_space(
        self, _name: str, operation: Callable[[SignalScoutRun], Any]
    ) -> None:
        run = self._run(self._scout("signals-scout-general", space=None))

        with self.assertRaises(NoSpace):
            operation(run)

    @parameterized.expand(
        [
            ("scout_left_the_space",),
            ("collection_deleted",),
            ("scout_deleted",),
            ("scout_moved_to_another_space",),
            ("scout_joined_after_dispatch",),
        ]
    )
    def test_a_run_reaches_only_the_space_it_was_dispatched_in(self, change: str) -> None:
        run = self.scout_run
        if change == "scout_left_the_space":
            logic.detach_scout(self.space, self.scout.id)
        elif change == "collection_deleted":
            # The file system API deletes an empty folder without Django's cascade, which leaves the space row.
            FileSystem.objects.filter(pk=self.space.collection_id)._raw_delete(FileSystem.objects.db)
        elif change == "scout_deleted":
            SignalScoutConfig.objects.for_team(self.team.id).filter(pk=self.scout.id).delete()
        elif change == "scout_moved_to_another_space":
            logic.attach_scouts(logic.create_space(team=self.team, user=self.user, name="Billing"), [self.scout.id])
        else:
            scout = self._scout("signals-scout-general", space=None)
            run = self._run(scout)
            logic.attach_scouts(self.space, [scout.id])

        with self.assertRaises(NoSpace):
            scout_api.get_run_space(run)
        with self.assertRaises(NoSpace):
            scout_api.update_run_space(run, description="From cart to receipt.")

        assert not SignalSpace.all_teams.filter(description="From cart to receipt.").exists()

    @parameterized.expand(
        [
            (f"{posture}_{name}", posture, write)
            for posture in (
                "emit_turned_off_during_the_run",
                "dispatched_dry_then_emit_turned_on",
                "dispatch_posture_not_stamped",
            )
            for name, write in _WRITES
        ]
    )
    def test_a_dry_run_cannot_change_its_space(
        self, _name: str, posture: str, write: Callable[[SignalScoutRun], Any]
    ) -> None:
        scouts = SignalScoutConfig.objects.for_team(self.team.id).filter(pk=self.scout.pk)
        run = self.scout_run
        if posture == "dispatched_dry_then_emit_turned_on":
            scouts.update(emit=False)
            self.scout.refresh_from_db()
            run = self._run(self.scout)
        elif posture == "dispatch_posture_not_stamped":
            run.metadata = {"space_id": str(self.space.id)}
            run.save()
        scouts.update(emit=posture != "emit_turned_off_during_the_run")
        before = self._stored_space()

        with self.assertRaises(exceptions.ValidationError) as refusal:
            write(run)

        assert "dry-run" in str(refusal.exception.detail)
        assert self._stored_space() == before

    @parameterized.expand(
        [
            (f"{write}_{change}", write, change)
            for write in ("update", "context", "reports", "propose_spec", "update_spec")
            for change in ("scout_moved", "emit_turned_off")
        ]
    )
    def test_a_change_during_the_write_rolls_it_back(self, _name: str, write: str, change: str) -> None:
        report = self._report()
        spec = documents.create_spec(
            self.space,
            title="Retry card declines",
            body_markdown="Retry once.",
            evidence_report_ids=[],
            report_team_id=self.team.id,
            created_by=None,
            proposed_by_scout=_SKILL,
        )
        version = documents.get_context(self.space, reader=None).version
        target, name, invoke = {
            "update": (
                logic,
                "update_space",
                lambda: scout_api.update_run_space(self.scout_run, description="From cart to receipt."),
            ),
            "context": (
                documents,
                "replace_context",
                lambda: scout_api.replace_run_space_context(
                    self.scout_run, markdown="## Learned", base_version=version
                ),
            ),
            "reports": (
                membership,
                "add_reports",
                lambda: scout_api.add_run_space_reports(self.scout_run, report_ids=[report.id]),
            ),
            "propose_spec": (
                documents,
                "create_spec",
                lambda: scout_api.propose_run_space_spec(
                    self.scout_run, title="Refunds", body_markdown="", evidence_report_ids=[]
                ),
            ),
            "update_spec": (
                documents,
                "update_spec",
                lambda: scout_api.update_run_space_spec(
                    self.scout_run, spec.id, body_markdown="Retry twice.", base_version=spec.body_version
                ),
            ),
        }[write]
        real_write = getattr(target, name)

        def write_then_change(*args: Any, **kwargs: Any) -> Any:
            written = real_write(*args, **kwargs)
            if change == "scout_moved":
                logic.attach_scouts(logic.create_space(team=self.team, user=self.user, name="Billing"), [self.scout.id])
            else:
                SignalScoutConfig.objects.for_team(self.team.id).filter(pk=self.scout.pk).update(emit=False)
            return written

        def stored() -> tuple[Any, ...]:
            return (
                self._stored_space(),
                documents.get_context(self.space, reader=None),
                documents.get_spec(self.space, spec.id, reader=None, report_team_id=self.space.team_id),
            )

        before = stored()

        with (
            patch.object(target, name, side_effect=write_then_change),
            CaptureQueriesContext(connection) as queries,
            self.assertRaises(NoSpace if change == "scout_moved" else exceptions.ValidationError) as refusal,
        ):
            invoke()

        locks = [q["sql"] for q in queries if " FOR " in q["sql"]]
        assert f'FROM "{SignalScoutConfig._meta.db_table}"' in locks[-1]
        assert locks[-1].endswith("FOR NO KEY UPDATE")
        assert change == "scout_moved" or "dry-run" in str(refusal.exception)
        assert stored() == before

    @parameterized.expand(
        [
            (f"{reason}_{name}", reason, operation)
            for reason in ("left_the_organization", "deactivated", "email_outside_the_verified_domains")
            for name, operation in _OPERATIONS
        ]
    )
    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_every_operation_refuses_a_person_who_cannot_open_the_project(
        self, _name: str, reason: str, operation: Callable[[SignalScoutRun], Any]
    ) -> None:
        if reason == "left_the_organization":
            OrganizationMembership.objects.filter(user=self.user, organization=self.organization).delete()
        elif reason == "email_outside_the_verified_domains":
            OrganizationDomain.objects.create(
                organization=self.organization, domain="hedgebox.example.com", verified_at=timezone.now()
            )
            self.organization.enforce_verified_domains = True
            self.organization.save()
        else:
            self.user.is_active = False
            self.user.save()

        with self.assertRaises(exceptions.PermissionDenied):
            operation(self.scout_run)

    def test_a_refused_goal_list_leaves_the_description_as_it_was(self) -> None:
        with self.assertRaises(serializers.ValidationError):
            scout_api.update_run_space(
                self.scout_run,
                description="From cart to receipt.",
                goals=[GoalDraft(text="Fewer failed payments", insight_short_id="no-such-insight")],
            )

        assert SignalSpace.all_teams.get(pk=self.space.pk).description == ""

    def test_reports_of_another_project_cannot_be_filed(self) -> None:
        report = self._report(team=Team.objects.create(organization=self.organization, name="Other project"))

        with self.assertRaises(serializers.ValidationError):
            scout_api.add_run_space_reports(self.scout_run, report_ids=[report.id])

        assert not SignalSpaceReport.all_teams.filter(report_id=report.id).exists()

    @parameterized.expand([("live", True), ("dry_run", False)])
    def test_reads_the_scouts_own_space(self, _name: str, emit: bool) -> None:
        SignalScoutConfig.objects.for_team(self.team.id).filter(pk=self.scout.id).update(emit=emit)
        insight = Insight.objects.create(team=self.team, name="Payment failures", saved=True)
        logic.replace_goals(
            self.space,
            [GoalDraft(text="Fewer failed payments", insight_short_id=insight.short_id), GoalDraft(text="Faster page")],
            team=self.team,
            user=self.user,
            created_by=self.user,
        )
        spec = documents.create_spec(
            self.space,
            title="Retry card declines",
            body_markdown="Retry once before failing.",
            evidence_report_ids=[],
            report_team_id=self.team.id,
            created_by=None,
            proposed_by_scout=_SKILL,
        )
        other = logic.create_space(team=self.team, user=self.user, name="Billing", description="Invoices.")
        self._scout("signals-scout-billing", space=other)
        documents.create_spec(
            other,
            title="Invoice reminders",
            body_markdown="Send one reminder.",
            evidence_report_ids=[],
            report_team_id=self.team.id,
            created_by=self.user,
        )

        space = scout_api.get_run_space(self.scout_run)

        assert (space.id, space.name, space.description) == (self.space.id, "Checkout", "")
        assert [(goal.text, goal.insight.short_id if goal.insight else None) for goal in space.goals] == [
            ("Fewer failed payments", insight.short_id),
            ("Faster page", None),
        ]
        assert "## Learned" in space.context_markdown
        assert space.context_version == documents.get_context(self.space, reader=None).version
        assert space.open_specs == [OpenSpec(id=spec.id, title="Retry card declines", state="proposed")]

    def test_lists_every_open_spec(self) -> None:
        specs = [
            documents.create_spec(
                self.space,
                title=f"Spec {index}",
                body_markdown="",
                evidence_report_ids=[],
                report_team_id=self.team.id,
                created_by=None,
                proposed_by_scout=_SKILL,
            )
            for index in range(51)
        ]

        open_specs = scout_api.get_run_space(self.scout_run).open_specs

        assert sorted(str(spec.id) for spec in open_specs) == sorted(str(spec.id) for spec in specs)

    def test_reading_the_space_costs_the_same_for_any_number_of_goals(self) -> None:
        insights = [Insight.objects.create(team=self.team, name=f"Funnel {index}", saved=True) for index in range(3)]

        def read_with_goals(count: int) -> int:
            drafts = [GoalDraft(text=f"Goal {i}", insight_short_id=insights[i].short_id) for i in range(count)]
            logic.replace_goals(self.space, drafts, team=self.team, user=self.user, created_by=self.user)
            with CaptureQueriesContext(connection) as queries:
                scout_api.get_run_space(self.scout_run)
            return len(queries)

        read_with_goals(1)

        assert read_with_goals(3) == read_with_goals(1)

    def test_writes_reach_only_the_scouts_own_space(self) -> None:
        other = logic.create_space(team=self.team, user=self.user, name="Billing")
        self._scout("signals-scout-billing", space=other)
        other_context = documents.get_context(other, reader=None)
        report = self._report()

        updated = scout_api.update_run_space(
            self.scout_run, description="From cart to receipt.", goals=[GoalDraft(text="Fewer failed payments")]
        )
        scout_api.add_run_space_reports(self.scout_run, report_ids=[report.id])
        scout_api.replace_run_space_context(
            self.scout_run,
            markdown="## Learned\n- 2026-11-30: retries hide card declines.\n",
            base_version=scout_api.get_run_space(self.scout_run).context_version,
        )

        space = scout_api.get_run_space(self.scout_run)
        assert (updated.description, [goal.text for goal in updated.goals]) == (
            "From cart to receipt.",
            ["Fewer failed payments"],
        )
        assert space.description == "From cart to receipt."
        assert [goal.text for goal in space.goals] == ["Fewer failed payments"]
        assert list(
            SignalSpaceGoal.all_teams.filter(space_id=self.space.pk).values_list("created_by_id", flat=True)
        ) == [None]
        assert "retries hide card declines" in space.context_markdown
        assert list(SignalSpaceReport.all_teams.filter(report_id=report.id).values_list("space_id", "source")) == [
            (self.space.id, SignalSpaceReport.Source.SCOUT)
        ]
        assert SignalSpace.all_teams.get(pk=other.pk).description == ""
        assert not SignalSpaceGoal.all_teams.filter(space_id=other.pk).exists()
        assert documents.get_context(other, reader=None) == other_context

    @parameterized.expand([("fields",), ("nothing",), ("nothing_with_the_space_deleted",)])
    def test_update_answers_with_the_state_it_wrote(self, sent: str) -> None:
        guarded_write = scout_api._guarded_write

        @contextmanager
        def guard_with_other_writes(run: SignalScoutRun) -> Iterator[Any]:
            with guarded_write(run) as access:
                if sent == "nothing_with_the_space_deleted":
                    logic.delete_space(access.space)
                yield access
            if sent == "fields":
                logic.update_space(self.space, team=self.team, user=self.user, description="Refunds first.")
                logic.replace_goals(
                    self.space, [GoalDraft(text="Faster refunds")], team=self.team, user=self.user, created_by=None
                )

        changes: dict[str, Any] = (
            {"description": "From cart to receipt.", "goals": [GoalDraft(text="Fewer failed payments")]}
            if sent == "fields"
            else {}
        )
        with patch.object(scout_api, "_guarded_write", side_effect=guard_with_other_writes):
            if sent == "nothing_with_the_space_deleted":
                with self.assertRaises(NoSpace):
                    scout_api.update_run_space(self.scout_run, **changes)
                return
            updated = scout_api.update_run_space(self.scout_run, **changes)

        if sent == "fields":
            assert (updated.description, [goal.text for goal in updated.goals]) == (
                "From cart to receipt.",
                ["Fewer failed payments"],
            )
        else:
            assert updated == scout_api.get_run_space(self.scout_run)

    def test_a_scout_proposes_specs_as_itself_and_never_moves_their_state(self) -> None:
        report = self._report()
        proposed = scout_api.propose_run_space_spec(
            self.scout_run, title="Retry card declines", body_markdown="Retry once.", evidence_report_ids=[report.id]
        )
        accepted = documents.update_spec(
            self.space,
            proposed.id,
            SpecChanges(state=SignalSpaceSpec.State.DRAFT),
            report_team_id=self.team.id,
            user=self.user,
        )

        edited = scout_api.update_run_space_spec(
            self.scout_run, proposed.id, body_markdown="Retry twice.", base_version=accepted.body_version
        )

        assert (proposed.state, proposed.proposed_by) == ("proposed", SpecProposer(kind="scout", name=_SKILL))
        assert [evidence.report_id for evidence in proposed.evidence] == [report.id]
        assert edited.state == "draft"
        assert (
            documents.get_spec(self.space, proposed.id, reader=None, report_team_id=self.space.team_id).body_markdown
            == "Retry twice."
        )

    def test_a_scout_cannot_reach_a_spec_in_another_space(self) -> None:
        other = logic.create_space(team=self.team, user=self.user, name="Billing")
        spec = documents.create_spec(
            other,
            title="Invoice reminders",
            body_markdown="Send one reminder.",
            evidence_report_ids=[],
            report_team_id=self.team.id,
            created_by=self.user,
        )
        before = documents.get_spec(other, spec.id, reader=None, report_team_id=other.team_id)

        with self.assertRaises(SignalSpaceSpec.DoesNotExist):
            scout_api.update_run_space_spec(
                self.scout_run, spec.id, body_markdown="Send ten reminders.", base_version=spec.body_version
            )

        assert documents.get_spec(other, spec.id, reader=None, report_team_id=other.team_id) == before
