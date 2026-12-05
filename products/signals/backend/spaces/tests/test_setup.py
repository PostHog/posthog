import json
from collections.abc import Callable
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, Team, User
from posthog.models.file_system.file_system import FileSystem
from posthog.models.file_system.file_system_view_log import FileSystemViewLog
from posthog.models.integration import Integration
from posthog.models.integration_repository_cache import IntegrationRepositoryCacheEntry
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.access_control.backend.facade.testing import create_access_control
from products.dashboards.backend.facade.testing import create_dashboard
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.artefact_schemas import Dismissal
from products.signals.backend.constants import FIRST_SPACE_REQUEST_KEY, FIRST_SPACE_SCOUT
from products.signals.backend.models import (
    SignalReport,
    SignalReportArtefact,
    SignalScoutConfig,
    SignalScoutRun,
    SignalSourceConfig,
)
from products.signals.backend.report_generation.team_membership import MembershipRoster, MemberTeam
from products.signals.backend.scout_harness.config_registry import live_scout_skill_names, register_missing_configs
from products.signals.backend.scout_harness.lazy_seed import HARNESS_SEEDED_BY
from products.signals.backend.scout_harness.profile.builders import build_inventory
from products.signals.backend.scout_harness.run_gates import ScoutRunRejection, ScoutRunRejectionKind
from products.signals.backend.scout_harness.runner import run_signals_scout
from products.signals.backend.spaces import documents, logic, setup
from products.signals.backend.spaces.contracts import (
    FirstSpaceRequest,
    FirstSpaceSetup,
    GoalDraft,
    ScoutDraft,
    SetupRefused,
    SetupStatus,
)
from products.signals.backend.spaces.models import SignalSpace, SignalSpaceGoal, SignalSpaceReport
from products.skills.backend.models.skills import LLMSkill

_SETUP = "products.signals.backend.spaces.setup"
_EXISTING_SCOUT = "signals-scout-checkout"
_CONTEXT = "## What this space is for\n\nCheckout, from cart to receipt.\n\n## Open questions\n\n- Who owns refunds?\n"
_CODEOWNERS = (
    "# Owners\n"
    "/billing/ @Requester teammate@example.com # the billing rota\n"
    "/search/ @someone-else # escalate to @Requester\n"
    "/plans/ @example-org/payments\n"
)


def _everything(rows: QuerySet) -> QuerySet:
    return rows


def _plan(**overrides: Any) -> FirstSpaceSetup:
    fields: dict[str, Any] = {
        "name": "Checkout",
        "description": "Card payments and the receipt page.",
        "goals": [GoalDraft(text="More carts reach a receipt.")],
        "context_markdown": _CONTEXT,
        "attach_scouts": [],
        "create_scouts": [],
        "report_ids": [],
        **overrides,
    }
    return FirstSpaceSetup(**fields)


def _draft(display_name: str = "Checkout health") -> ScoutDraft:
    return ScoutDraft(
        display_name=display_name,
        instructions="Watch `checkout_completed` and `payment_failed`. Report a failure rate that doubles.",
        tags=["Checkout"],
    )


def _context_json(run_note: str) -> dict[str, Any]:
    return json.loads(run_note.split("\n\n", 2)[2])


class TestFirstSpaceSetup(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        payload = patch(
            "products.signals.backend.scout_harness.team_limits.read_flag_payload",
            return_value={"guaranteed_team_ids": [self.team.id]},
        )
        payload.start()
        self.addCleanup(payload.stop)
        self.dispatched_run_id = uuid4()
        self.dispatch = MagicMock(return_value=self.dispatched_run_id)
        for target, replacement in (
            ("start_first_space_signals_scout_run", self.dispatch),
            ("sync_connect", MagicMock()),
        ):
            patcher = patch(f"{_SETUP}.{target}", replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _skill(self, *, author: User | None = None) -> None:
        LLMSkill.objects.create(
            team=self.team,
            name=FIRST_SPACE_SCOUT,
            description="d",
            body="b",
            metadata={"seeded_by": HARNESS_SEEDED_BY},
            created_by=author,
        )

    def _config(self, skill_name: str = FIRST_SPACE_SCOUT, **fields: Any) -> SignalScoutConfig:
        defaults: dict[str, Any] = {"enabled": False, "emit": True, "enabled_by": self.user}
        return SignalScoutConfig.objects.for_team(self.team.id).create(
            team=self.team, skill_name=skill_name, **{**defaults, **fields}
        )

    def _run(
        self,
        config: SignalScoutConfig,
        *,
        requester: User | None = None,
        status: str = "in_progress",
        metadata: dict[str, Any] | None = None,
        request: dict[str, Any] | None = None,
    ) -> SignalScoutRun:
        Task = apps.get_model("tasks", "Task")
        TaskRun = apps.get_model("tasks", "TaskRun")
        creator = requester or self.user
        task = Task.objects.create(
            team=self.team,
            title="scout run",
            description="scout run",
            origin_product=Task.OriginProduct.SIGNALS_SCOUT,
            created_by=creator,
        )
        stamped = {"requester_id": creator.id, "may_create_scouts": True, "emit": True} if request is None else request
        return SignalScoutRun.objects.for_team(self.team.id).create(
            team=self.team,
            task_run=TaskRun.objects.create(task=task, team=self.team, status=status),
            scout_config=config,
            skill_name=config.skill_name,
            skill_version=1,
            metadata={**({FIRST_SPACE_REQUEST_KEY: stamped} if stamped else {}), **(metadata or {})},
        )

    def _report(self, title: str = "Card declines", **fields: Any) -> SignalReport:
        defaults: dict[str, Any] = {"status": SignalReport.Status.READY, "first_visible_at": timezone.now()}
        return SignalReport.objects.create(
            team=self.team, title=title, summary="Declines rose.", **{**defaults, **fields}
        )

    def _setup_run(
        self, *, may_create_scouts: bool = True, emit: bool = True, live_emit: bool = True
    ) -> SignalScoutRun:
        request = {"requester_id": self.user.id, "may_create_scouts": may_create_scouts, "emit": emit}
        return self._run(self._config(emit=live_emit), request=request)

    def _refusal_code(self, call: Callable[[], Any]) -> str:
        with self.assertRaises(SetupRefused) as refused:
            call()
        return refused.exception.code

    def _start(self, user: User | None = None) -> SetupStatus:
        return setup.start_first_space_setup(
            team=self.team, user=user or self.user, may_create_scouts=True, visible=_everything
        )

    def _context(self) -> dict[str, Any]:
        built = setup.build_first_space_context(self.team, self.user, may_create_scouts=True, visible=_everything)
        return _context_json(built.prompt_context())

    def _member(self, email: str) -> User:
        return User.objects.create_and_join(self.organization, email, "password", first_name="Member")

    def _become_a_member_under_access_control(self) -> None:
        self.organization.available_product_features = [
            {"name": AvailableFeature.ACCESS_CONTROL, "key": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def test_apply_writes_the_whole_setup_as_the_person_who_asked(self) -> None:
        run = self._setup_run()
        existing = self._config(_EXISTING_SCOUT, enabled=True)
        insight = Insight.objects.create(team=self.team, name="Checkout completion", saved=True)
        reports = [self._report("Card declines"), self._report("Receipt page errors")]

        space = setup.apply_first_space_setup(
            run,
            _plan(
                goals=[
                    GoalDraft(text="More carts reach a receipt.", insight_short_id=insight.short_id),
                    GoalDraft(text="Fewer declined cards."),
                    GoalDraft(text="Shipped checkout fixes keep working."),
                ],
                attach_scouts=[_EXISTING_SCOUT],
                create_scouts=[_draft()],
                report_ids=[report.id for report in reports],
            ),
        )

        assert logic.space_name(SignalSpace.live(self.team.id).get(pk=space.pk)) == "Checkout"
        goals = SignalSpaceGoal.all_teams.filter(space_id=space.pk).order_by("position")
        assert [(goal.text, goal.insight_id, goal.created_by_id) for goal in goals] == [
            ("More carts reach a receipt.", insight.id, self.user.id),
            ("Fewer declined cards.", None, self.user.id),
            ("Shipped checkout fixes keep working.", None, self.user.id),
        ]
        assert documents.get_context(space, reader=self.user).markdown == _CONTEXT
        scouts = SignalScoutConfig.objects.for_team(self.team.id).filter(space_id=space.pk)
        new_scout = scouts.exclude(pk=existing.pk).get()
        assert existing.pk in {scout.pk for scout in scouts}
        assert (new_scout.display_name, new_scout.tags, new_scout.created_by_id) == (
            "Checkout health",
            ["checkout"],
            self.user.id,
        )
        assert set(SignalSpaceReport.all_teams.filter(space_id=space.pk).values_list("report_id", "source")) == {
            (report.id, SignalSpaceReport.Source.SCOUT) for report in reports
        }
        run.refresh_from_db()
        assert (run.metadata or {})[setup.SETUP_SPACE_KEY] == str(space.id)

    def test_only_the_first_space_scout_can_set_up_a_space(self) -> None:
        run = self._run(self._config("signals-scout-general", enabled=True))

        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan())) == "not_first_space_run"
        assert not SignalSpace.objects.for_team(self.team.id).exists()

    def test_a_second_call_from_the_same_run_is_refused(self) -> None:
        run = self._setup_run()
        first = setup.apply_first_space_setup(run, _plan())

        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan(name="Billing"))) == "already_set_up"
        assert list(SignalSpace.objects.for_team(self.team.id).values_list("id", flat=True)) == [first.id]

    def test_the_write_locks_the_run_row_before_it_reads_the_marker(self) -> None:
        run = self._setup_run()

        with CaptureQueriesContext(connection) as queries:
            setup.apply_first_space_setup(run, _plan())

        statements = [query["sql"] for query in queries.captured_queries]
        begin = next(index for index, sql in enumerate(statements) if sql.startswith("SAVEPOINT"))
        first = statements[begin + 1]
        assert f'FROM "{SignalScoutRun._meta.db_table}"' in first
        assert "FOR UPDATE" in first

    def test_the_recheck_locks_the_existing_scouts_in_id_order_before_attaching_them(self) -> None:
        run = self._setup_run()
        self._config(_EXISTING_SCOUT, enabled=True)
        table = SignalScoutConfig._meta.db_table

        with CaptureQueriesContext(connection) as queries:
            setup.apply_first_space_setup(run, _plan(attach_scouts=[_EXISTING_SCOUT]))

        statements = [query["sql"] for query in queries.captured_queries]
        attach = next(
            index for index, sql in enumerate(statements) if sql.startswith(f'UPDATE "{table}"') and '"space_id"' in sql
        )
        assert any(
            f'FROM "{table}"' in sql
            and '"skill_name" IN' in sql
            and f'ORDER BY "{table}"."id"' in sql
            and "FOR UPDATE" in sql
            for sql in statements[:attach]
        )

    @parameterized.expand(
        [
            ("goals", lambda test: {"goals": [GoalDraft(text=f"Goal {index}") for index in range(4)]}),
            ("new_scouts", lambda test: {"create_scouts": [_draft(f"Checkout scout {index}") for index in range(4)]}),
            ("reports", lambda test: {"report_ids": [test._report(f"Report {index}").id for index in range(51)]}),
        ]
    )
    def test_a_setup_over_a_cap_writes_nothing(
        self, _name: str, overrides: Callable[["TestFirstSpaceSetup"], dict[str, Any]]
    ) -> None:
        run = self._setup_run()
        scouts_before = SignalScoutConfig.objects.for_team(self.team.id).count()

        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan(**overrides(self)))) == "over_limit"
        assert not SignalSpace.objects.for_team(self.team.id).exists()
        assert SignalScoutConfig.objects.for_team(self.team.id).count() == scouts_before

    @parameterized.expand(
        [
            ("name_taken", {"name": "Billing"}, "name_taken"),
            (
                "missing_insight",
                {"goals": [GoalDraft(text="More carts.", insight_short_id="missing1")]},
                "invalid_goal",
            ),
            ("unknown_report", {"report_ids": [UUID(int=1)]}, "invalid_reports"),
            ("credential_cannot_create_scouts", {}, "cannot_create_scouts", False),
        ]
    )
    def test_a_failure_part_way_through_writes_nothing(
        self, _name: str, overrides: dict[str, Any], expected_code: str, may_create_scouts: bool = True
    ) -> None:
        run = self._setup_run(may_create_scouts=may_create_scouts)
        existing = self._config(_EXISTING_SCOUT, enabled=True)
        logic.create_space(team=self.team, user=self.user, name="Billing")
        spaces_before = set(SignalSpace.objects.for_team(self.team.id).values_list("id", flat=True))
        skills_before = LLMSkill.objects.filter(team=self.team).count()

        plan = _plan(attach_scouts=[_EXISTING_SCOUT], create_scouts=[_draft()], **overrides)

        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, plan)) == expected_code
        assert set(SignalSpace.objects.for_team(self.team.id).values_list("id", flat=True)) == spaces_before
        assert not SignalScoutConfig.objects.for_team(self.team.id).filter(display_name="Checkout health").exists()
        assert LLMSkill.objects.filter(team=self.team).count() == skills_before
        existing.refresh_from_db()
        assert existing.space_id is None
        run.refresh_from_db()
        assert setup.SETUP_SPACE_KEY not in (run.metadata or {})

    def test_a_run_whose_credential_cannot_create_scouts_still_writes_a_setup_without_them(self) -> None:
        run = self._setup_run(may_create_scouts=False)

        space = setup.apply_first_space_setup(run, _plan())

        assert SignalSpace.live(self.team.id).filter(pk=space.pk).exists()

    @parameterized.expand(
        [
            ("no_request_on_the_run", {}),
            ("request_names_someone_else", None),
        ]
    )
    def test_a_run_that_does_not_act_for_the_person_who_asked_writes_nothing(
        self, _name: str, request: dict[str, Any] | None
    ) -> None:
        if request is None:
            request = {"requester_id": self._member("teammate@example.com").id, "may_create_scouts": True, "emit": True}
        run = self._run(self._config(), request=request)

        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan())) == "requester_unavailable"
        assert not SignalSpace.objects.for_team(self.team.id).exists()

    @parameterized.expand([("emit_off_at_dispatch", False, True), ("emit_off_now", True, False)])
    def test_a_run_writes_only_when_its_scout_could_write_at_dispatch_and_still_can(
        self, _name: str, emit_at_dispatch: bool, emit_now: bool
    ) -> None:
        self._skill()
        config = self._config(emit=emit_at_dispatch)
        self._start()
        request = self.dispatch.call_args.kwargs["request"]
        SignalScoutConfig.objects.for_team(self.team.id).filter(pk=config.pk).update(emit=emit_now)
        stamped = {"requester_id": request.requester_id, "may_create_scouts": True, "emit": request.emit}
        run = self._run(config, request=stamped)

        assert request.emit is emit_at_dispatch
        assert self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan())) == "dry_run"
        assert not SignalSpace.objects.for_team(self.team.id).exists()

    def test_a_scout_in_another_space_refuses_the_whole_setup(self) -> None:
        run = self._setup_run()
        billing = logic.create_space(team=self.team, user=self.user, name="Billing")
        taken = self._config(_EXISTING_SCOUT, enabled=True, space=billing)

        code = self._refusal_code(lambda: setup.apply_first_space_setup(run, _plan(attach_scouts=[_EXISTING_SCOUT])))

        assert code == "scouts_in_other_space"
        taken.refresh_from_db()
        assert taken.space_id == billing.id
        assert list(SignalSpace.objects.for_team(self.team.id).values_list("id", flat=True)) == [billing.id]

    def test_a_scout_a_person_attaches_after_the_first_check_stays_where_they_put_it(self) -> None:
        run = self._setup_run()
        billing = logic.create_space(team=self.team, user=self.user, name="Billing")
        scout = self._config(_EXISTING_SCOUT, enabled=True)
        real_check = setup._check_attachable
        calls = 0

        def check_then_attach(*args: Any) -> None:
            nonlocal calls
            real_check(*args)
            calls += 1
            if calls == 1:
                # The person attaches the scout between the setup's first check and its lock.
                logic.attach_scouts(billing, [scout.id])

        with patch(f"{_SETUP}._check_attachable", side_effect=check_then_attach):
            code = self._refusal_code(
                lambda: setup.apply_first_space_setup(run, _plan(attach_scouts=[_EXISTING_SCOUT]))
            )

        assert code == "scouts_in_other_space"
        scout.refresh_from_db()
        assert scout.space_id == billing.id
        assert list(SignalSpace.objects.for_team(self.team.id).values_list("id", flat=True)) == [billing.id]
        run.refresh_from_db()
        assert setup.SETUP_SPACE_KEY not in (run.metadata or {})

    def test_start_dispatches_once_and_reports_running_until_the_run_writes_its_row(self) -> None:
        self._skill()

        status = self._start()

        assert status == SetupStatus(status="running", run_id=self.dispatched_run_id)
        assert self.dispatch.call_count == 1
        assert self.dispatch.call_args.kwargs["team_id"] == self.team.id
        assert self.dispatch.call_args.kwargs["run_note"].startswith("# First-space context")
        assert self.dispatch.call_args.kwargs["request"] == FirstSpaceRequest(
            requester_id=self.user.id, may_create_scouts=True, emit=True
        )
        config = SignalScoutConfig.objects.for_team(self.team.id).get(skill_name=FIRST_SPACE_SCOUT)
        assert (config.enabled, config.enabled_by_id, config.last_run_at is not None) == (False, self.user.id, True)
        assert setup.first_space_setup_status(team=self.team, user=self.user).status == "running"
        assert self._refusal_code(lambda: self._start()) == "run_in_flight"
        assert self.dispatch.call_count == 1

    @parameterized.expand(
        [
            ("temporal_refused", WorkflowAlreadyStartedError("workflow-id", "RunSignalsScoutWorkflow")),
            ("outcome_unknown", RuntimeError("the connection dropped")),
        ]
    )
    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_a_failed_dispatch_keeps_the_person_who_asked_and_clears_the_pending_request(
        self, _name: str, error: Exception
    ) -> None:
        self._skill()
        earlier = self._member("earlier@example.com")
        self._config(enabled_by=earlier, last_run_at=timezone.now() - timedelta(days=2))
        self.dispatch.side_effect = error

        with self.assertRaises((SetupRefused, RuntimeError)):
            self._start()

        config = SignalScoutConfig.objects.for_team(self.team.id).get(skill_name=FIRST_SPACE_SCOUT)
        assert (config.enabled_by_id, config.last_run_at) == (self.user.id, None)
        assert setup.first_space_setup_status(team=self.team, user=self.user).status == "none"

    @parameterized.expand(
        [
            ("session", None, True),
            ("key_without_scout_scopes", ["inbox:write"], False),
            ("key_with_only_skill_scope", ["inbox:write", "llm_skill:write"], False),
            ("key_with_only_scout_scope", ["inbox:write", "signal_scout:write"], False),
            ("key_with_scout_scopes", ["inbox:write", "llm_skill:write", "signal_scout:write"], True),
            ("full_access_key", ["*"], True),
        ]
    )
    def test_the_credential_decides_whether_the_setup_may_create_scouts(
        self, _name: str, scopes: list[str] | None, expected: bool
    ) -> None:
        self._skill()
        if scopes is not None:
            raw = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="setup", user=self.user, secure_value=hash_key_value(raw), scopes=scopes
            )
            self.client.logout()
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw}")

        response = self.client.post(f"/api/projects/{self.team.id}/signals/spaces/setup/")

        assert response.status_code == 202, response.json()
        assert self.dispatch.call_args.kwargs["request"].may_create_scouts is expected
        assert _context_json(self.dispatch.call_args.kwargs["run_note"])["may_create_scouts"] is expected

    @parameterized.expand(
        [
            ("no_rule", None, ["Hidden board", "Shown board"], ["My board", "My insight"], False),
            ("rule_on_one_board", "901", [], ["My insight"], True),
            ("rule_on_every_board", "", [], ["My insight"], True),
        ]
    )
    def test_the_context_names_only_files_any_member_can_open(
        self, _name: str, dashboard_rule: str | None, opened: list[str], created: list[str], boards_named: bool
    ) -> None:
        self._skill()
        other = self._member("other@example.com")
        for ref, name in (("901", "Hidden board"), ("902", "Shown board")):
            FileSystem.objects.create(team=self.team, path=name, depth=1, type="dashboard", ref=ref, created_by=other)
            FileSystemViewLog.objects.create(team=self.team, user=self.user, type="dashboard", ref=ref)
        for kind, ref, name in (("dashboard", "903", "My board"), ("insight", "ab1", "My insight")):
            FileSystem.objects.create(team=self.team, path=name, depth=1, type=kind, ref=ref, created_by=self.user)
        # A sibling environment the person can open, which a reader of the run's task may not.
        development = Team.objects.create(organization=self.organization, project=self.project, name="Development")
        for kind, ref, name in (("dashboard", "904", "Development board"), ("insight", "ab2", "Development insight")):
            FileSystem.objects.create(team=development, path=name, depth=1, type=kind, ref=ref, created_by=self.user)
        FileSystemViewLog.objects.create(team=development, user=self.user, type="dashboard", ref="904")
        staging = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        FileSystem.objects.create(team=staging, path="Staging area", depth=1, type="folder")
        FileSystem.objects.create(team=self.team, path="Checkout", depth=1, type="folder")
        self._become_a_member_under_access_control()
        if dashboard_rule is not None:
            create_access_control(
                team_id=self.team.id, resource="dashboard", resource_id=dashboard_rule or None, access_level="none"
            )
        create_access_control(
            team_id=staging.id,
            resource="project",
            resource_id=str(staging.id),
            access_level="none",
            organization_member_id=self.organization_membership.id,
        )

        response = self.client.post(f"/api/projects/{self.team.id}/signals/spaces/setup/")

        assert response.status_code == 202, response.json()
        context = _context_json(self.dispatch.call_args.kwargs["run_note"])
        assert sorted(item["name"] for item in context["person"]["recently_opened"]) == opened
        assert sorted(item["name"] for item in context["person"]["created"]) == created
        assert (
            "the titles of the person's dashboards, because this project has access rules for them"
            in context["not_gathered"]
        ) is boards_named
        assert context["collections"] == ["Checkout"]

    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_recently_opened_holds_only_insights_dashboards_and_notebooks(self) -> None:
        opened = (("dashboard", "Checkout board"), ("link", "Pricing page link"), ("hog_flow", "Welcome flow"))
        for minutes_ago, (kind, name) in zip((5, 4, 3), opened):
            FileSystem.objects.create(team=self.team, path=name, depth=1, type=kind, ref=f"{kind}-1")
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type=kind,
                ref=f"{kind}-1",
                viewed_at=timezone.now() - timedelta(minutes=minutes_ago),
            )
        # Newer dashboards the person opened that are gone or hidden from them must not use up the limit.
        FileSystem.objects.create(team=self.team, path="Hidden board", depth=1, type="dashboard", ref="hidden")
        for minutes_ago, ref in ((2, "hidden"), (1, "deleted")):
            FileSystemViewLog.objects.create(
                team=self.team,
                user=self.user,
                type="dashboard",
                ref=ref,
                viewed_at=timezone.now() - timedelta(minutes=minutes_ago),
            )

        with patch(f"{_SETUP}._MAX_ITEMS", 1):
            built = setup.build_first_space_context(
                self.team, self.user, may_create_scouts=True, visible=lambda rows: rows.exclude(ref="hidden")
            )

        assert [item.name for item in built.person.recently_opened] == ["Checkout board"]
        assert not any(entry.startswith("person.recently_opened") for entry in built.truncated)

    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_the_project_summary_strips_app_urls_and_names_no_dashboards(self) -> None:
        create_dashboard(
            team_id=self.team.id,
            name="Revenue board",
            created_by_id=self._member("other@example.com").id,
            last_accessed_at=timezone.now(),
        )
        inventory = build_inventory(self.team).model_dump(mode="json")
        assert [dashboard["name"] for dashboard in inventory["recent_dashboards"]] == ["Revenue board"]
        inventory["project_context"]["app_urls"] = [
            "https://user:secret@app.example.com:8443/checkout?token=abc123#receipt",
            "https://*.example.com",
            "https://[::1]:8443/app",
            "http://localhost:0/",
            "not a url",
        ]
        profile = SimpleNamespace(payload={"inventory": inventory})

        with patch(f"{_SETUP}.get_project_profile", return_value=profile):
            context = self._context()

        assert context["project"]["app_urls"] == [
            "https://app.example.com:8443/checkout",
            "https://*.example.com",
            "https://[::1]:8443/app",
            "http://localhost:0/",
        ]
        assert "Revenue board" not in json.dumps(context)

    def _github(self, *, repositories: int = 2, installations: int = 1) -> list[MagicMock]:
        """Connected GitHub installations whose client reads the cached repository list and CODEOWNERS."""
        clients = []
        for index in range(installations):
            integration = Integration.objects.create(team=self.team, kind="github")
            client = MagicMock()
            client.integration_id = integration.id
            client.list_all_cached_repositories.return_value = [
                {"full_name": f"example-org/repo-{index}-{number}", "pushed_at": f"2026-11-{20 - number:02d}T00:00:00Z"}
                for number in range(repositories)
            ]
            client.get_file_contents.return_value = {"content": _CODEOWNERS, "sha": "abc"}
            clients.append(client)
        factory = patch(f"{_SETUP}.GitHubIntegration", side_effect=clients)
        self.github_factory = factory.start()
        self.addCleanup(factory.stop)
        login = patch.object(User, "get_github_login", return_value="Requester")
        login.start()
        self.addCleanup(login.stop)
        roster = MembershipRoster(
            synced=True,
            read_failed=False,
            teams_by_login={
                "requester": (MemberTeam(provider="github", slug="payments", name="Payments", is_maintainer=False),)
            },
            covered_slugs=frozenset({"payments"}),
        )
        roster_patch = patch(f"{_SETUP}.resolve_membership_roster", return_value=roster)
        roster_patch.start()
        self.addCleanup(roster_patch.stop)
        return clients

    def test_github_evidence_names_only_the_persons_match_and_stored_directories(self) -> None:
        (client,) = self._github()
        IntegrationRepositoryCacheEntry.objects.create(
            integration_id=client.integration_id,
            team=self.team,
            full_name="example-org/repo-0-0",
            default_branch="main",
            default_branch_sha="abc",
            tree_paths="billing/api.py\nsearch/index.py\nREADME.md",
        )

        context = self._context()

        assert context["person"]["github_teams"] == ["payments"]
        repositories = {repository["full_name"]: repository for repository in context["github"]["repositories"]}
        assert repositories["example-org/repo-0-0"]["top_level_directories"] == ["billing", "search"]
        assert repositories["example-org/repo-0-1"]["top_level_directories"] is None
        assert [
            (entry["pattern"], entry["matched"])
            for entry in context["github"]["codeowners_for_person"]
            if entry["repository"] == "example-org/repo-0-0"
        ] == [("/billing/", ["@requester"])]
        serialized = json.dumps(context)
        assert "teammate@example.com" not in serialized
        assert "billing rota" not in serialized
        assert any(
            "example-org/repo-0-1, which the repository cache does not hold" in gap for gap in context["not_gathered"]
        )

    @parameterized.expand(
        [
            ("not_utf8", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")),
            ("a_directory", TypeError("list indices must be integers or slices, not str")),
        ]
    )
    def test_an_unreadable_codeowners_file_is_no_evidence_not_a_failed_setup(
        self, _name: str, error: Exception
    ) -> None:
        (client,) = self._github()
        client.get_file_contents.side_effect = error

        context = self._context()

        assert context["github"]["codeowners_for_person"] == []
        assert [repository["full_name"] for repository in context["github"]["repositories"]] == [
            "example-org/repo-0-0",
            "example-org/repo-0-1",
        ]

    def test_only_the_first_installations_are_read(self) -> None:
        clients = self._github(installations=4, repositories=1)

        context = self._context()

        assert self.github_factory.call_count == 3
        for client in clients[:3]:
            client.list_all_cached_repositories.assert_called_once_with(
                max_repos=setup._MAX_LISTED_REPOSITORIES, allow_refresh=False
            )
        assert len(context["github"]["repositories"]) == 3
        assert any(entry.startswith("github.repositories: from the first 3 of 4") for entry in context["truncated"])

    @parameterized.expand(
        [
            ("collections", "collections: the first 50", lambda built: built.collections, 50),
            (
                "recently_opened",
                "person.recently_opened: the first 20",
                lambda built: built.person.recently_opened,
                20,
            ),
            ("roles", "person.roles: the first 20", lambda built: built.person.roles, 20),
            ("github_teams", "person.github_teams: the first 20", lambda built: built.person.github_teams, 20),
        ]
    )
    def test_a_long_list_is_cut_and_named_in_truncated(
        self, case: str, note: str, kept: Callable[[setup.FirstSpaceContext], list[Any]], cap: int
    ) -> None:
        roles: list[SimpleNamespace] = []
        if case == "collections":
            for index in range(setup._MAX_COLLECTIONS + 1):
                FileSystem.objects.create(team=self.team, path=f"Area {index:03d}", depth=1, type="folder")
        elif case == "recently_opened":
            for index in range(setup._MAX_ITEMS + 1):
                FileSystem.objects.create(
                    team=self.team, path=f"Board {index}", depth=1, type="dashboard", ref=str(index)
                )
                FileSystemViewLog.objects.create(team=self.team, user=self.user, type="dashboard", ref=str(index))
        elif case == "roles":
            roles = [SimpleNamespace(name=f"Role {index}") for index in range(25)]
        else:
            teams = tuple(
                MemberTeam(provider="github", slug=f"team-{index}", name=f"Team {index}", is_maintainer=False)
                for index in range(setup._MAX_ITEMS + 1)
            )
            roster = MembershipRoster(
                synced=True,
                read_failed=False,
                teams_by_login={"requester": teams},
                covered_slugs=frozenset(team.slug for team in teams),
            )
            for patcher in (
                patch.object(User, "get_github_login", return_value="Requester"),
                patch(f"{_SETUP}.resolve_membership_roster", return_value=roster),
            ):
                patcher.start()
                self.addCleanup(patcher.stop)

        with patch(f"{_SETUP}.access_control.list_user_roles", return_value=roles):
            built = setup.build_first_space_context(self.team, self.user, may_create_scouts=True, visible=_everything)

        assert len(kept(built)) == cap
        assert note in built.truncated, built.truncated

    @parameterized.expand(
        [
            ("reports", "recent_reports: cut to"),
            ("roles", "person.roles: cut to"),
            ("product_description", "project.product_description: left out"),
        ]
    )
    def test_the_note_fits_its_size_budget_and_names_each_cut(self, case: str, note: str) -> None:
        roles: list[SimpleNamespace] = []
        profile = None
        if case == "reports":
            for index in range(40):
                self._report(f"Report {index} " + "x" * 200)
        elif case == "roles":
            roles = [SimpleNamespace(name=f"Role {index} " + "x" * 300) for index in range(25)]
        else:
            inventory = build_inventory(self.team).model_dump(mode="json")
            inventory["project_context"]["product_description"] = "x" * 10_000
            profile = SimpleNamespace(payload={"inventory": inventory})

        with (
            patch(f"{_SETUP}._MAX_CONTEXT_BYTES", 4000),
            patch(f"{_SETUP}.access_control.list_user_roles", return_value=roles),
            patch(f"{_SETUP}.get_project_profile", return_value=profile),
        ):
            built = setup.build_first_space_context(self.team, self.user, may_create_scouts=True, visible=_everything)

        assert len(built.prompt_context().encode()) <= 4000
        assert any(entry.startswith(note) for entry in built.truncated), built.truncated

    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_recent_reports_are_every_fileable_report_the_person_may_see(self) -> None:
        resolved = self._report("Resolved yesterday", status=SignalReport.Status.RESOLVED)
        dismissed = self._report("Dismissed as noise", status=SignalReport.Status.SUPPRESSED)
        # The clock is pinned, so these two are dated earlier on purpose: every report below is newer.
        SignalReport.objects.filter(pk__in=[resolved.pk, dismissed.pk]).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        # The newest reports merged away, so they must not take the places under the cap.
        for index in range(3):
            merged = self._report(f"Merged into another {index}", status=SignalReport.Status.SUPPRESSED)
            SignalReportArtefact.objects.create(
                team=self.team,
                report=merged,
                type=SignalReportArtefact.ArtefactType.DISMISSAL,
                content=Dismissal(reason="merged").model_dump_json(),
            )
        # Valid dismissal JSON that the text match misses: it takes a place under the limit and is dropped after.
        spaced = self._report("Merged, spelled with spaces", status=SignalReport.Status.SUPPRESSED)
        SignalReportArtefact.objects.create(
            team=self.team,
            report=spaced,
            type=SignalReportArtefact.ArtefactType.DISMISSAL,
            content='{"reason" : "merged"}',
        )
        self._report("Deleted", status=SignalReport.Status.DELETED)
        self._report("Not visible yet", first_visible_at=None)
        old = self._report("Too old")
        SignalReport.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=31))

        with patch(f"{_SETUP}._MAX_RECENT_REPORTS", 2):
            context = self._context()

        assert {report["id"] for report in context["recent_reports"]} == {str(resolved.id), str(dismissed.id)}
        assert not any(entry.startswith("recent_reports") for entry in context["truncated"])

    def test_collection_names_are_distinct_and_leave_out_reserved_names_before_the_cap(self) -> None:
        staging = Team.objects.create(organization=self.organization, project=self.project, name="Staging")
        for team in (self.team, staging):
            for name in ("Billing", "Unfiled"):
                FileSystem.objects.create(team=team, path=name, depth=1, type="folder")
        for name in ("Users", "Webhooks"):
            FileSystem.objects.create(team=self.team, path=name, depth=1, type="folder")

        with patch(f"{_SETUP}._MAX_COLLECTIONS", 2):
            context = self._context()

        assert context["collections"] == ["Billing", "Webhooks"]
        assert not any(entry.startswith("collections") for entry in context["truncated"])

    def test_recent_reports_are_empty_for_a_person_who_cannot_read_reports(self) -> None:
        self._report("Card declines")

        with patch(f"{_SETUP}.may_read_reports", return_value=False):
            context = self._context()

        assert context["recent_reports"] == []
        assert "recent reports, because the person cannot read inbox reports" in context["not_gathered"]

    @parameterized.expand(
        [
            ("ai_consent_required",),
            ("scouts_cannot_emit",),
            ("not_enrolled",),
            ("quota_limited",),
            ("run_in_flight",),
            ("not_a_member",),
            ("scout_not_ready",),
            ("acting_user_mismatch",),
        ]
    )
    def test_start_refused_by_a_gate_dispatches_nothing(self, gate: str) -> None:
        requester = self.user
        if gate != "scout_not_ready":
            self._skill()
        if gate == "ai_consent_required":
            self.organization.is_ai_data_processing_approved = False
            self.organization.save()
        elif gate == "scouts_cannot_emit":
            SignalSourceConfig.objects.create(
                team=self.team,
                source_product=SignalSourceConfig.SourceProduct.SIGNALS_SCOUT,
                source_type=SignalSourceConfig.SourceType.CROSS_SOURCE_ISSUE,
                enabled=False,
            )
        elif gate == "not_enrolled":
            patcher = patch(
                "products.signals.backend.scout_harness.team_limits.read_flag_payload",
                return_value={"guaranteed_team_ids": []},
            )
            patcher.start()
            self.addCleanup(patcher.stop)
        elif gate == "quota_limited":
            rejection = ScoutRunRejection(
                kind=ScoutRunRejectionKind.THROTTLED, reason="quota_limited", detail="New scout runs are paused."
            )
            patcher = patch(f"{_SETUP}.check_spend_gates", return_value=rejection)
            patcher.start()
            self.addCleanup(patcher.stop)
        elif gate == "run_in_flight":
            self._run(self._config(), status="in_progress")
        elif gate == "not_a_member":
            requester = User.objects.create(email="outsider@example.com", first_name="Outsider")
        elif gate == "acting_user_mismatch":
            LLMSkill.objects.filter(team=self.team, name=FIRST_SPACE_SCOUT).update(
                created_by=self._member("editor@example.com")
            )
        stamped_before = list(
            SignalScoutConfig.objects.for_team(self.team.id).values_list("enabled_by_id", "last_run_at")
        )

        assert self._refusal_code(lambda: self._start(requester)) == gate
        assert self.dispatch.call_count == 0
        assert (
            list(SignalScoutConfig.objects.for_team(self.team.id).values_list("enabled_by_id", "last_run_at"))
            == stamped_before
        )

    @parameterized.expand(
        [
            ("written", "completed", True, "done"),
            ("in_progress", "in_progress", False, "running"),
            ("ended_without_a_space", "completed", False, "failed"),
            ("asked_by_someone_else", "in_progress", False, "none"),
            ("older_than_many_other_requests", "completed", True, "done"),
            ("config_deleted_after_the_run", "completed", True, "done"),
        ]
    )
    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_status_follows_the_latest_run_the_person_asked_for(
        self, case: str, task_status: str, written: bool, expected: str
    ) -> None:
        requester = self._member("teammate@example.com") if case == "asked_by_someone_else" else self.user
        config = self._config(enabled_by=requester, last_run_at=timezone.now() - timedelta(hours=1))
        space_id = uuid4()
        run = self._run(
            config,
            requester=requester,
            status=task_status,
            metadata={setup.SETUP_SPACE_KEY: str(space_id)} if written else None,
        )
        if case == "older_than_many_other_requests":
            # The clock is pinned, so the person's run is dated earlier on purpose: every teammate run
            # below is newer, which puts the person's run outside the newest 20.
            SignalScoutRun.objects.for_team(self.team.id).filter(pk=run.pk).update(
                created_at=timezone.now() - timedelta(minutes=5)
            )
            teammate = self._member("teammate@example.com")
            for _ in range(21):
                self._run(config, requester=teammate, status="completed")
            config.enabled_by = teammate
            config.save()
        elif case == "config_deleted_after_the_run":
            config.delete()

        status = setup.first_space_setup_status(team=self.team, user=self.user)

        assert status.status == expected
        assert status.space_id == (space_id if written else None)
        assert status.run_id == (None if expected == "none" else run.id)

    @time_machine.travel("2026-10-02T12:00:00Z", tick=False)
    def test_a_request_with_no_run_row_after_the_dispatch_window_failed(self) -> None:
        self._config(last_run_at=timezone.now() - setup.DISPATCH_TIMEOUT - timedelta(minutes=1))

        assert setup.first_space_setup_status(team=self.team, user=self.user).status == "failed"

    def test_no_schedule_or_sync_starts_the_first_space_scout(self) -> None:
        self._skill()

        register_missing_configs(self.team.id)

        assert not SignalScoutConfig.objects.for_team(self.team.id).filter(skill_name=FIRST_SPACE_SCOUT).exists()
        self._config(enabled=True)
        assert FIRST_SPACE_SCOUT not in live_scout_skill_names(self.team.id)
        with self.assertRaises(ValueError):
            run_signals_scout(team_id=self.team.id, skill_name=FIRST_SPACE_SCOUT, triggered_by="schedule")
