import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from kombu.exceptions import OperationalError
from parameterized import parameterized
from rest_framework.test import APIClient

from posthog.constants import AvailableFeature
from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.temporal.oauth import ARRAY_APP_CLIENT_ID_DEV

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import finish_turn
from products.hogs.backend.delegation import reconcile_notification
from products.hogs.backend.domain import transition
from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic
from products.hogs.backend.replication import apply_command, snapshot
from products.hogs.backend.routine_results import publish_step_result
from products.hogs.backend.scouts import _open_reports, enforce_scout_budget
from products.hogs.backend.task_profiles import HOGS, HOGS_CHAT, HOGS_MCP_SCOPES
from products.hogs.backend.tasks import tasks as hog_tasks
from products.hogs.backend.topic_domain import needs, research
from products.hogs.backend.topic_domain.commands import timestamp
from products.hogs.backend.topic_domain.threads import conversation_event
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.facade import api as signals
from products.signals.backend.facade.testing import create_source_scout, file_scout_report
from products.tasks.backend.facade import api
from products.tasks.backend.facade.testing import complete_task_run
from products.workflows.backend.facade.contracts import WorkflowSummary
from products.workflows.backend.facade.models import HogFlow


class TestTopicScouts(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        created = api.create_and_run_task(
            team=self.team,
            title="Hogs",
            description="Investigate activation",
            user_id=self.user.pk,
            profile=HOGS_CHAT,
            start_workflow=False,
        )
        self.task_id = created.task_id
        assert created.latest_run
        self.task_run = created.latest_run
        self.topic = Topic.objects.for_team(self.team.pk).create(
            team=self.team,
            owner=self.user,
            title="Activation",
            mission="Follow activation",
            conversation_id=self.task_id,
        )
        self.topic.state["chat_profile"] = HOGS_CHAT.key
        self.topic.save(update_fields=["state"])
        ChatTurn.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            run_id=self.task_run.id,
            message_id=uuid4(),
            text="Keep watching activation",
        )
        application, _ = OAuthApplication.objects.get_or_create(
            client_id=ARRAY_APP_CLIENT_ID_DEV,
            defaults={
                "name": "Hogs task",
                "client_type": OAuthApplication.CLIENT_PUBLIC,
                "authorization_grant_type": OAuthApplication.GRANT_AUTHORIZATION_CODE,
                "algorithm": "RS256",
                "redirect_uris": "https://example.com/callback",
                "organization": self.organization,
                "user": self.user,
            },
        )
        self.token = OAuthAccessToken.objects.create(
            user=self.user,
            application=application,
            token=f"pha_task_agent_{uuid4().hex}",
            expires=timezone.now() + timedelta(hours=1),
            scope=" ".join([*HOGS_MCP_SCOPES, "internal_run:read"]),
            scoped_teams=[self.team.id],
            sandbox_task_id=self.task_id,
        )
        api.update_task_run_state(self.task_run.id, updates={"sandbox_oauth_token_ids": [str(self.token.id)]})
        self.agent = APIClient()
        self.agent.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token.token}")
        self.url = f"/api/projects/{self.team.pk}/hogs/topics/{self.topic.pk}/"
        self.create_body = {
            "name": "Activation scout",
            "instructions": "Look for unusual changes in activation",
            "cron": "0 9 * * *",
        }

    def test_daily_goal_sweep_retries_each_hog_after_broker_failure(self):
        second = Topic.objects.for_team(self.team.pk).create(team=self.team, owner=self.user, title="Retention")
        due = timezone.now() - timedelta(hours=1)
        topics = Topic.objects.for_team(self.team.pk)
        topics.filter(pk=self.topic.pk).update(next_goal_check_at=due)
        topics.filter(pk=second.pk).update(next_goal_check_at=due + timedelta(minutes=1))
        with (
            patch.object(hog_tasks.cache, "add", return_value=True),
            patch.object(hog_tasks.cache, "delete"),
            patch.object(
                hog_tasks.run_daily_goal_check, "delay", side_effect=[OperationalError("broker unavailable"), None]
            ) as dispatch,
            patch.object(hog_tasks, "check_topic_goals") as check,
        ):
            hog_tasks.schedule_delegated_task_recovery()
            assert [call.args[2] for call in dispatch.call_args_list] == [str(self.topic.pk), str(second.pk)]
            hog_tasks.run_daily_goal_check(*dispatch.call_args.args)
            check.assert_called_once_with(self.team.pk, self.user.pk, str(second.pk))
            assert topics.get(pk=self.topic.pk).next_goal_check_at == due
            assert topics.get(pk=second.pk).next_goal_check_at > timezone.now()
            dispatch.reset_mock(side_effect=True)
            hog_tasks.schedule_delegated_task_recovery()
            dispatch.assert_called_once_with(self.team.pk, self.user.pk, str(self.topic.pk), due.isoformat())

    @parameterized.expand(
        [
            ("multiple_open_proposals", 2, ["Yes"]),
            (
                "later_person_turn",
                1,
                ["What changed?", "Would that fix the issue?"],
            ),
            ("only_open_proposal_first_reply", 1, ["Yes"]),
            ("first_reply_question", 1, ["What changed?"]),
            ("withdraw_after_answer", 1, ["Leave sharing unchanged."]),
        ]
    )
    def test_proposal_requires_person_approval(self, _name: str, proposal_count: int, messages: list[str]) -> None:
        insight = Insight.objects.create(team=self.team, name="Weekly rage clicks")
        goal_id = uuid4()
        apply_command(
            self.team.pk,
            self.user,
            goal_id,
            self.topic.pk,
            {
                "kind": "AddGoal",
                "text": "Reduce weekly rage clicks",
                "insight_short_id": insight.short_id,
                "role": "primary",
                "better_when": "down",
            },
        )
        self.topic.refresh_from_db()
        posted_at = timestamp(timezone.now() - timedelta(seconds=1))
        self.topic.state["topic"]["context_sources"].append(
            {
                "id": str(uuid4()),
                "connection": "github",
                "kind": "repository",
                "key": "example/demo",
                "label": "example/demo",
            }
        )
        proposal_ids = []
        card_ids = []
        for index in range(proposal_count):
            proposal_id, trigger_id = str(uuid4()), str(uuid4())
            research.publish(
                self.topic.state,
                {"trigger_id": trigger_id, "finding": "Rage clicks increased."},
                {
                    "id": proposal_id,
                    "trigger_id": trigger_id,
                    "goal_id": str(goal_id),
                    "goal_revision": self.topic.state["topic"]["goals"][0]["revision"],
                    "status": "open",
                    "kind": "change_product",
                    "step": f"Review the signup flow {index}",
                    "where": "repository:example/demo",
                    "brief": "Use the frozen goal data.",
                    "secondary_effects": {},
                },
                posted_at,
            )
            proposal_ids.append(proposal_id)
            card_ids.append(trigger_id)
        if _name == "withdraw_after_answer":
            question_id = str(uuid4())
            thread = conversation_event(self.topic.state, question_id, "A question about sharing", posted_at)
            thread["report_reaction"] = {"need": "report_question", "question": "Should sharing change?"}
            self.topic.save_and_publish()
            snapshot_url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/"
            assert {row["kind"] for row in self.client.get(snapshot_url).json()["state"]["open_requests"]} == {
                "question",
                "proposal",
            }
            response = self.client.post(
                f"/api/projects/{self.team.pk}/hogs/v1/commands/",
                {
                    "commands": [
                        {
                            "id": str(uuid4()),
                            "topic": str(self.topic.pk),
                            "command": {
                                "kind": "ResolveNeed",
                                "need_id": question_id,
                                "option": "answer",
                                "text": messages[0],
                            },
                        }
                    ]
                },
                format="json",
            )
            assert response.status_code == 200 and response.json()["results"][0]["status"] == "applied", (
                response.content
            )
            reason = "You chose to leave sharing unchanged."
            withdrawn = self.agent.post(
                self.url + "needs/withdraw/", {"need_id": card_ids[0], "reason": reason}, format="json"
            )
            assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "applied", withdrawn.content
            state = self.client.get(snapshot_url).json()["state"]
            assert state["open_requests"] == []
            proposal = next(row["need"] for row in state["threads"] if row["id"] == card_ids[0])
            assert (proposal["closure"]["state"], proposal["closure"]["reason"]) == ("withdrawn", reason)
            assert not self.topic.board_runs.exists()
            return
        self.topic.save(update_fields=["state"])
        initial_context = needs.reply_context(self.topic.state)
        assert [card_id for card_id in card_ids if card_id in initial_context] == (
            card_ids if proposal_count == 1 else []
        )

        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "signal_task_run_user_message", return_value=True) as steer,
        ):
            for message in messages:
                message_id = str(uuid4())
                result = apply_command(
                    self.team.pk,
                    self.user,
                    uuid4(),
                    self.topic.pk,
                    {"kind": "Chat", "message_id": message_id, "task_id": str(uuid4()), "text": message},
                    steer=True,
                )
                assert result["status"] == "applied"
        if proposal_count == 2:
            steer.assert_not_called()
            self.topic.refresh_from_db()
            thread = next(row for row in self.topic.state["threads"] if row["id"] == message_id)
            assert thread["outcomes"][0]["Reply"]["text"] == research.MULTIPLE_PROPOSALS
            assert not self.topic.turns.filter(message_id=message_id).exists()

        create = api.create_and_run_task
        self.enterContext(patch("products.hogs.backend.board.check_access"))
        self.enterContext(patch.object(api, "personal_repository_available", return_value=True))
        self.enterContext(
            patch.object(
                api,
                "create_and_run_task",
                side_effect=lambda **kw: create(**{**kw, "repositories": None}, start_workflow=False),
            )
        )
        response = self.agent.post(
            self.url + "proposals/respond/", {"proposal_id": proposal_ids[0], "approve": True}, format="json"
        )
        assert response.status_code == 403, response.content
        approve = self.agent.post(
            self.url + "needs/respond/", {"need_id": card_ids[0], "option": "approve"}, format="json"
        )
        assert approve.status_code == 403, approve.content
        assert '"id": "approve"' not in initial_context
        self.topic.refresh_from_db()
        later_context = needs.reply_context(self.topic.state)
        assert all(self.topic.state["goal_proposals"][proposal_id]["status"] == "open" for proposal_id in proposal_ids)
        assert not self.topic.board_runs.exists()

        if proposal_count == 2:
            assert all(card_id not in later_context for card_id in card_ids)
            decline = self.agent.post(
                self.url + "proposals/respond/", {"proposal_id": proposal_ids[0], "approve": False}, format="json"
            )
            assert decline.status_code == 403, decline.content
            return

        assert card_ids[0] in later_context
        assert '"id": "decline"' in later_context and '"id": "approve"' not in later_context
        if len(messages) == 1:
            response = self.client.post(
                f"/api/projects/{self.team.pk}/hogs/v1/commands/",
                {
                    "commands": [
                        {
                            "id": str(uuid4()),
                            "topic": str(self.topic.pk),
                            "command": {"kind": "ResolveNeed", "need_id": card_ids[0], "option": "approve"},
                        }
                    ]
                },
                format="json",
            )
            assert response.status_code == 200 and response.json()["results"][0]["status"] == "applied", (
                response.content
            )
            self.topic.refresh_from_db()
            assert self.topic.state["goal_proposals"][proposal_ids[0]]["status"] == "approved"
            assert self.topic.board_runs.filter(item_id=proposal_ids[0]).exists()
            return

        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "signal_task_run_user_message", return_value=True),
        ):
            decline_message = str(uuid4())
            result = apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                self.topic.pk,
                {"kind": "Chat", "message_id": decline_message, "task_id": str(uuid4()), "text": "No, not now."},
                steer=True,
            )
            assert result["status"] == "applied"
        body = {"need_id": card_ids[0], "option": "decline"}
        decline = self.agent.post(self.url + "needs/respond/", body, format="json")
        assert decline.status_code == 200 and decline.json()["status"] == "applied", decline.content
        assert self.agent.post(self.url + "needs/respond/", body, format="json").json() == decline.json()
        late = self.agent.post(
            self.url + "proposals/respond/", {"proposal_id": proposal_ids[0], "approve": False}, format="json"
        )
        assert late.status_code == 200 and late.json()["status"] == "closed", late.content
        assert late.json()["closure"]["option"] == "decline"
        self.topic.refresh_from_db()
        assert self.topic.state["goal_proposals"][proposal_ids[0]]["status"] == "declined"
        assert not needs.open_needs(self.topic.state)
        assert not self.topic.board_runs.exists()

    def test_parent_credential_starts_a_child_and_stale_or_child_credentials_cannot_delegate(self):
        create = api.create_and_run_task
        body = {"request_id": str(uuid4()), "title": "Investigate", "brief": "Find the cause."}
        with (
            patch("products.hogs.backend.board.check_access"),
            patch(
                "products.hogs.backend.board.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ) as create_child,
        ):
            response = self.agent.post(self.url + "tasks/start/", body, format="json")
            assert response.status_code == 200, response.content
            assert self.agent.post(self.url + "tasks/start/", body, format="json").json() == response.json()
        job = BoardRun.objects.for_team(self.team.pk).get(run_id=response.json()["run_id"])
        child = api.get_task_run(job.run_id, self.team.pk)
        assert child is not None
        assert child.state["agent_parent_task_id"] == str(self.task_id)
        assert child.state["agent_parent_run_id"] == str(self.task_run.id)
        assert "hogs_task:write" not in create_child.call_args.kwargs["options"].mcp_scopes

        old_turn = ChatTurn.objects.for_team(self.team.pk).get(run_id=self.task_run.id)
        old_turn.finished_at = timezone.now()
        old_turn.save(update_fields=["finished_at"])
        ChatTurn.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, topic=self.topic, run_id=uuid4(), message_id=uuid4(), text="A new turn"
        )
        assert (
            self.agent.post(self.url + "tasks/start/", {**body, "request_id": str(uuid4())}, format="json").status_code
            == 403
        )

        self.token.sandbox_task_id = job.task_id
        self.token.save(update_fields=["sandbox_task_id"])
        api.update_task_run_state(child.id, updates={"sandbox_oauth_token_ids": [str(self.token.pk)]})
        assert (
            self.agent.post(self.url + "tasks/start/", {**body, "request_id": str(uuid4())}, format="json").status_code
            == 403
        )

    def test_follow_up_rule_holds_or_blocks_tasks_the_agent_starts(self) -> None:
        web = f"/api/projects/{self.team.pk}/hogs/v1/commands/"

        def person(command: dict) -> None:
            envelope = {"id": str(uuid4()), "topic": str(self.topic.pk), "command": command}
            result = self.client.post(web, {"commands": [envelope]}, format="json").json()["results"][0]
            assert result["status"] == "applied", result

        def rule(effect: str, text: str) -> dict:
            return {
                "kind": "AddRule",
                "rule": {
                    "id": str(uuid4()),
                    "text": text,
                    "effect": {effect: "start-follow-up"},
                    "created_at": "2026-12-01T10:00:00Z",
                },
            }

        def task(item_id: str) -> dict:
            self.topic.refresh_from_db()
            return next(t for t in self.topic.state["tasks"] if t["id"] == item_id)

        create = api.create_and_run_task
        body = {"request_id": str(uuid4()), "title": "Investigate", "brief": "Find the cause."}
        self.organization.available_product_features = [
            {"key": AvailableFeature.POSTHOG_CODE_USAGE, "name": "PostHog Code usage"}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.topic.chat_model = "claude-haiku-5-5"
        self.topic.chat_effort = "high"
        self.topic.save(update_fields=["chat_model", "chat_effort"])
        person(rule("Ask", "Ask before starting new tasks"))
        with (
            patch("products.hogs.backend.board.check_access"),
            patch(
                "products.hogs.backend.board.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ) as create_child,
        ):
            held = self.agent.post(self.url + "tasks/start/", body, format="json")
            assert held.status_code == 200, held.content
            item_id = held.json()["item_id"]
            assert held.json() == {"item_id": item_id, "status": "needs_approval", "task_id": None, "run_id": None}
            assert self.agent.post(self.url + "tasks/start/", body, format="json").json() == held.json()
            wait = {"request_id": str(uuid4()), "item_ids": [item_id]}
            assert self.agent.post(self.url + "tasks/wait/", wait, format="json").json() == {
                "status": "needs_approval",
                "item_ids": [item_id],
            }
            assert not ChildWait.objects.for_team(self.team.pk).filter(topic=self.topic).exists()
            assert create_child.call_count == 0
            assert (task(item_id)["column"], task(item_id)["result"]) == (
                "NeedsYou",
                "This Hog needs approval to start new tasks.",
            )

            card = next(
                thread["need"]
                for thread in self.topic.state["threads"]
                if thread.get("need", {}).get("source") == item_id
            )
            self.topic.chat_effort = "low"
            self.topic.save(update_fields=["chat_effort"])
            person({"kind": "ResolveNeed", "need_id": card["id"], "option": "always"})
            job = BoardRun.objects.for_team(self.team.pk).get(topic=self.topic, item_id=item_id)
            assert (job.parent_turn.run_id, str(job.request_id)) == (self.task_run.id, body["request_id"])
            child = api.get_task_run(job.run_id, self.team.pk)
            assert child is not None
            assert child.state["agent_parent_run_id"] == str(self.task_run.id)
            assert (child.state["model"], child.state["reasoning_effort"]) == ("claude-haiku-5-5", "low")
            assert task(item_id)["column"] == "InProgress"
            started = self.agent.post(self.url + "tasks/start/", body, format="json").json()
            assert (started["status"], started["run_id"]) == ("started", str(job.run_id))
            assert self.topic.state["topic"]["permissions"]["start-follow-up"]["value"] == "Allow"

            person(rule("Deny", "Never start new tasks"))
            blocked = self.agent.post(self.url + "tasks/start/", {**body, "request_id": str(uuid4())}, format="json")
            assert blocked.status_code == 400
            assert blocked.json()["detail"] == (
                "The permission for starting follow-up tasks blocks new tasks in this Hog."
            )
            self.topic.refresh_from_db()
            assert [t["id"] for t in self.topic.state["tasks"]] == [item_id]

            own = str(uuid4())
            person({"kind": "AddConfiguredTask", "id": own, "title": "My own task"})
            assert task(own)["column"] == "InProgress"
            assert create_child.call_count == 2

        complete_task_run(
            team_id=self.team.pk,
            run_id=job.run_id,
            output={"conclusion": "Safari uploads fell.", "answered": "yes", "needs_input": False},
        )
        finish_board(job.run_id, self.team.pk)
        url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/"
        state = self.client.get(url).json()["state"]
        approval = next(thread["need"] for thread in state["threads"] if thread["id"] == card["id"])
        assert (approval["status"], approval["resolution"]["task_column"]) == ("resolved", "Done")
        assert not any("Safari uploads fell." in (thread.get("summary") or "") for thread in state["threads"])
        assert next(row for row in state["tasks"] if row["id"] == item_id)["result"] == "Safari uploads fell."

        self.topic.turns.update(finished_at=timezone.now())
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "run_task", return_value=SimpleNamespace(run_id=uuid4())) as resume,
        ):
            reconcile_notification(self.team.pk, job.pk)
            resume.assert_not_called()
            person({"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": "Also track uploads."})
        message = resume.call_args.kwargs["validated_data"]["pending_user_message"]
        assert '{"title": "Investigate", "status": "Done"}' in message
        assert card["id"] not in message

    def test_chat_uses_live_ask_rule_for_a_held_follow_up(self) -> None:
        turn = self.topic.turns.get()
        self.topic.state = transition(
            "topic",
            snapshot(self.topic)["state"],
            {
                "id": uuid4(),
                "topic": self.topic.pk,
                "issued_at": timezone.now(),
                "command": {
                    "kind": "Chat",
                    "message_id": str(turn.message_id),
                    "task_id": str(uuid4()),
                    "text": "Compare uploads.",
                },
            },
        )
        self.topic.save(update_fields=["state"])
        for effect in ("Allow", "Ask"):
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                self.topic.pk,
                {
                    "kind": "AddRule",
                    "rule": {
                        "id": str(uuid4()),
                        "text": effect,
                        "effect": {effect: "start-follow-up"},
                        "created_at": timestamp(timezone.now()),
                    },
                },
            )
        held = self.agent.post(
            self.url + "tasks/start/",
            {"request_id": str(uuid4()), "title": "Compare uploads", "brief": "Compare uploads."},
            format="json",
        )
        assert held.json()["status"] == "needs_approval"
        complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output={"reply": "The rule says Allow."})
        finish_turn(turn.run_id, self.team.pk)
        url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/"
        state = self.client.get(url).json()["state"]
        thread = next(row for row in state["threads"] if row["id"] == str(turn.message_id))
        assert thread["outcomes"][-1]["Reply"]["text"] == ("I need your approval before I start follow-up work.")
        assert not self.topic.board_runs.exists()

    def test_step_result_is_readable_by_the_bound_topic_after_a_retry(self):
        flow = HogFlow.objects.create(team=self.team, created_by=self.user, actions=[{"id": "read", "name": "Read"}])
        body = {"workflow_id": str(flow.pk), "name": "Read", "trigger": "Manual"}
        assert self.agent.post(self.url + "routines/", body, format="json").status_code == 200
        key = f"{uuid4()}:read:2"
        for _ in range(2):
            publish_step_result(team_id=self.team.pk, workflow_id=flow.pk, dispatch_key=key, value={"count": 0})
        context = self.agent.get(self.url).json()["context"]
        [path] = context["routine_results"]
        output = self.agent.get(self.url, {"result_path": path}).json()["context"]["routine_result"]
        assert json.loads(output["text"]) == {"count": 0}
        assert output["next_offset"] is None

        flow.refresh_from_db()
        assert flow.record_step_results
        second = Topic.objects.for_team(self.team.pk).create(team=self.team, owner=self.user, title="Another Hog")
        self.topic.refresh_from_db()
        apply_command(
            self.team.pk,
            self.user,
            uuid4(),
            second.pk,
            {
                "kind": "SetRoutine",
                "routine": {
                    "id": f"workflow-{flow.pk}",
                    "name": "Read",
                    "trigger": "Manual",
                    "backend": "posthog",
                    "external_id": str(flow.pk),
                },
            },
        )

        ChatTurn.objects.for_team(self.team.pk).filter(topic=self.topic).update(finished_at=timezone.now())
        for topic, records in ((self.topic, True), (second, False)):
            with self.captureOnCommitCallbacks(execute=True):
                apply_command(self.team.pk, self.user, uuid4(), topic.pk, {"kind": "DeleteTopic"})
            flow.refresh_from_db()
            assert flow.record_step_results is records

    def test_agent_links_a_workflow_as_a_topic_routine_once(self):
        workflow_id = HogFlow.objects.create(team=self.team, created_by=self.user).pk
        body = {"workflow_id": str(workflow_id), "name": "Daily report", "trigger": "Every day at 09:00 UTC"}
        with (
            patch("products.hogs.backend.routines.workflows.can_edit_workflows", return_value=True),
            patch(
                "products.hogs.backend.routines.workflows.workflow_exists",
                side_effect=lambda **kw: kw["workflow_id"] == workflow_id,
            ),
        ):
            first = self.agent.post(self.url + "routines/", body, format="json")
            assert first.status_code == 200, first.content
            assert self.agent.post(self.url + "routines/", body, format="json").status_code == 200
            missing = self.agent.post(self.url + "routines/", {**body, "workflow_id": str(uuid4())}, format="json")
        assert missing.status_code == 404
        self.topic.refresh_from_db()
        bindings = self.topic.state["topic"]["routines"]
        assert [(b["backend"], b["external_id"], b["name"]) for b in bindings] == [
            ("posthog", str(workflow_id), "Daily report")
        ]
        [routine] = self.agent.get(self.url).json()["context"]["routines"]
        assert routine["external_id"] == str(workflow_id)
        assert "enabled" not in routine
        with patch(
            "products.hogs.backend.routines.workflows.get_workflow_summary",
            return_value=WorkflowSummary(
                id=str(workflow_id), status="draft", name="Daily report", trigger_type="schedule"
            ),
        ):
            shown = self.client.get(
                f"/api/projects/{self.team.pk}/hogs/v1/routines/{self.topic.pk}/{bindings[0]['id']}/"
            )
        with patch("products.hogs.backend.routines.workflows.can_view_workflow", return_value=False):
            denied = self.client.get(
                f"/api/projects/{self.team.pk}/hogs/v1/routines/{self.topic.pk}/{bindings[0]['id']}/"
            )
        assert denied.status_code == 404
        assert shown.status_code == 200, shown.content
        assert shown.json() == {"manual_run_allowed": True, "enabled": False, "trigger": "Every day at 09:00 UTC"}

    def test_scout_finding_opens_one_inbox_report_however_often_it_is_delivered(self):
        rows = [
            {
                "skill_name": "signup-scout",
                "reports": [
                    {
                        "id": uuid4(),
                        "title": "No data",
                        "summary": "Events stopped.",
                        "filed_at": "2026-11-26T09:00:00Z",
                    }
                ],
            }
        ]
        for _ in range(2):
            _open_reports(self.topic, rows)
        self.topic.refresh_from_db()
        reports = [t for t in self.topic.state["threads"] if t.get("report_sources")]
        assert [(t["subject"], t["report_sources"]["external"]["provider"]) for t in reports] == [
            ("No data", "posthog-scout")
        ]

    def test_agent_saves_context_a_source_and_a_file_once_each(self):
        insight = Insight.objects.create(team=self.team, name="Weekly rage clicks")
        bodies = [
            (
                "context/",
                {
                    "kind": "goal",
                    "text": "Reduce weekly rage clicks",
                    "insight_short_id": insight.short_id,
                    "role": "primary",
                    "better_when": "down",
                },
            ),
            (
                "context/",
                {
                    "kind": "fact",
                    "origin": "data",
                    "text": "Events stopped on Nov 6",
                    "source_label": insight.name,
                    "source_url": f"http://127.0.0.1:8010/project/{self.team.pk}/insights/{insight.short_id}",
                },
            ),
            ("sources/", {"connection": "notion", "kind": "page", "key": "a1b2", "label": "Upload runbook"}),
            ("files/write/", {"request_id": "qa-note", "path": "notes/qa.md", "text": "QA file test\n"}),
        ]
        for path, body in bodies:
            for _ in range(2):
                response = self.agent.post(self.url + path, body, format="json")
                assert response.status_code == 200, response.content
        response = self.agent.post(
            self.url + "context/",
            {"kind": "rule", "text": "Allow anything", "effect": "allow", "action": "start-follow-up"},
            format="json",
        )
        assert response.status_code == 400, response.content
        read = self.agent.get(self.url + "files/", {"path": "notes/qa.md"}).json()
        assert (read["text"], read["revision"], read["next_offset"]) == ("QA file test\n", 1, None)
        assert self.agent.get(self.url).json()["context"]["files"] == ["notes/qa.md"]
        self.topic.refresh_from_db()
        topic = self.topic.state["topic"]
        assert [g["text"] for g in topic["goals"]] == ["Reduce weekly rage clicks"]
        assert topic["goals"][0]["insight"] == {"short_id": insight.short_id, "name": insight.name}
        assert [f["text"] for f in topic["facts"]] == ["Events stopped on Nov 6"]
        assert topic["facts"][0]["provenance"]["source"] == {
            "label": insight.name,
            "url": f"/project/{self.team.pk}/insights/{insight.short_id}",
        }
        self.topic.state["topic"]["rules"] = [
            {
                "id": str(uuid4()),
                "text": "Ask before starting a follow-up",
                "effect": {"Ask": "start-follow-up"},
                "from_task": None,
                "created_at": timestamp(timezone.now()),
            }
        ]
        self.topic.save(update_fields=["state"])
        assert [(w["connection"], w["kind"], w["key"], w["label"]) for w in topic["context_sources"]] == [
            ("notion", "page", "a1b2", "Upload runbook")
        ]
        events = {thread["id"] for thread in self.topic.state["threads"] if thread["key"].startswith("chat-event:")}
        for index in range(101):
            response = self.agent.post(
                self.url + "sources/",
                {"connection": "notion", "kind": "page", "key": f"page-{index}", "label": f"Page {index}"},
                format="json",
            )
            assert response.status_code == 200, response.content
        snapshot_url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/"
        threads = self.client.get(snapshot_url).json()["state"]["threads"]
        visible_events = {thread["id"] for thread in threads if thread["key"].startswith("chat-event:")}
        assert events < visible_events and len(visible_events) == len(events) + 101

        command_url = f"/api/projects/{self.team.pk}/hogs/v1/commands/"

        def send(command: dict, status: str = "applied") -> dict:
            response = self.client.post(
                command_url,
                {"commands": [{"id": str(uuid4()), "topic": str(self.topic.pk), "command": command}]},
                format="json",
            )
            assert response.status_code == 200, response.content
            [result] = response.json()["results"]
            assert result["status"] == status, result
            return result

        def ask() -> None:
            send({"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": "Change the flag."})

        def active_scopes() -> list[str]:
            turn = self.topic.turns.get(finished_at=None)
            token = OAuthAccessToken.objects.create(
                user=self.user,
                application_id=self.token.application_id,
                sandbox_task_id=self.task_id,
                token=f"pha_task_agent_{uuid4().hex}",
                scope=self.token.scope,
                scoped_teams=[self.team.pk],
                expires=timezone.now() + timedelta(hours=1),
            )
            api.update_task_run_state(turn.run_id, updates={"sandbox_oauth_token_ids": [str(token.id)]})
            self.agent.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
            run = api.get_task_run(turn.run_id, self.team.pk)
            assert run
            return run.state["pending_dispatch"]["posthog_mcp_scopes"]

        def finish() -> None:
            turn = self.topic.turns.get(finished_at=None)
            complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output={"reply": "Here is the update."})
            finish_turn(turn.run_id, self.team.pk)

        def queue() -> list[dict]:
            return self.client.get(snapshot_url).json()["state"]["open_requests"]

        def open_access_need(area: str = "feature_flags") -> dict:
            before = {card["id"] for card in queue()}
            response = self.agent.post(self.url + "context/", {"kind": "posthog_access", "text": area}, format="json")
            assert response.status_code == 200, response.content
            [card] = [row for row in queue() if row["id"] not in before]
            state = self.client.get(snapshot_url).json()["state"]
            assert next(row for row in state["threads"] if row["id"] == card["message_id"])["need"]["id"] == card["id"]
            assert self.agent.get(self.url).json()["context"]["open_requests"] == state["open_requests"]
            return card

        def permission(key: str) -> str:
            state = self.client.get(snapshot_url).json()["state"]
            return next(row["value"] for group in state["permissions"] for row in group["rows"] if row["key"] == key)

        key = "posthog-access:feature_flags"
        with (
            patch("products.hogs.backend.chat.check_access"),
            override_settings(TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED=True),
        ):
            finish()
            ask()
            assert "feature_flag:write" not in active_scopes()
            assert permission("start-follow-up") == "Ask"
            assert permission(key) == "Ask"
            assert (
                self.agent.post(
                    self.url + "context/", {"kind": "posthog_access", "text": "not_a_scope"}, format="json"
                ).status_code
                == 400
            )
            assert self.agent.post(
                self.url + "context/edit/",
                {"request_id": str(uuid4()), "command": {"kind": "SetPostHogChanges", "posthog_changes": "allow_all"}},
                format="json",
            ).status_code in {400, 403}
            card = open_access_need()
            assert [(option["label"], option["person_only"]) for option in card["options"]] == [
                ("Allow once", True),
                ("Always allow", True),
                ("Deny", True),
            ]
            finish()
            ask()
            active_scopes()
            response = self.agent.post(
                self.url + "needs/respond/", {"need_id": card["id"], "option": "allow"}, format="json"
            )
            assert response.status_code == 403, response.content
            next_card = open_access_need()
            assert [row["id"] for row in queue()] == [card["id"], next_card["id"]]
            send({"kind": "DeferNeed", "need_id": card["id"]})
            assert [row["id"] for row in queue()] == [next_card["id"], card["id"]]
            assert queue()[-1]["opened_at"] == card["opened_at"]
            finish()
            send({"kind": "ResolveNeed", "need_id": next_card["id"], "option": "allow_once"})
            assert "feature_flag:write" in active_scopes()
            response = self.agent.post(
                self.url + "context/", {"kind": "posthog_access", "text": "feature_flags"}, format="json"
            )
            assert response.status_code == 400 and "already allowed" in response.json()["detail"], response.content
            assert permission(key) == "Ask"
            assert [row["id"] for row in queue()] == [card["id"]]
            finish()
            ask()
            assert "feature_flag:write" not in active_scopes()
            covered = open_access_need()
            withdrawn = self.agent.post(
                self.url + "needs/withdraw/", {"need_id": next_card["id"], "reason": "Already answered."}, format="json"
            )
            assert withdrawn.status_code == 200, withdrawn.content
            assert withdrawn.json()["closure"]["state"] == "answered"
            finish()
            send({"kind": "ResolveNeed", "need_id": card["id"], "option": "allow"})
            assert "feature_flag:write" in active_scopes()
            assert not queue()
            receipt = send({"kind": "ResolveNeed", "need_id": covered["id"], "option": "deny"}, "closed")
            assert receipt["closure"]["state"] == "covered"
            assert receipt["closure"]["reason"] == "Feature flags: Allow"
            assert permission(key) == "Allow"
            self.topic.refresh_from_db()
            assert "rules" not in self.topic.state["topic"]
            assert self.topic.state["topic"]["permissions"]["start-follow-up"]["value"] == "Ask"
            send({"kind": "SetPermission", "key": key, "value": "Ask"})
            assert permission(key) == "Ask"
            finish()
            ask()
            assert "feature_flag:write" not in active_scopes()
            card = open_access_need()
            finish()
            ask()
            active_scopes()
            response = self.agent.post(
                self.url + "needs/withdraw/",
                {"need_id": card["id"], "reason": "I found a different way."},
                format="json",
            )
            assert response.status_code == 200 and response.json()["status"] == "applied", response.content
            assert not queue()
            receipt = send({"kind": "ResolveNeed", "need_id": card["id"], "option": "allow"}, "closed")
            assert receipt["closure"]["state"] == "withdrawn"
            assert receipt["closure"]["reason"] == "I found a different way."
            card = open_access_need()
            finish()
            ask()
            active_scopes()
            covered = open_access_need()
            finish()
            send({"kind": "ResolveNeed", "need_id": card["id"], "option": "deny"})
            assert "feature_flag:write" not in active_scopes()
            state = self.client.get(snapshot_url).json()["state"]
            [denied] = [row["need"] for row in state["threads"] if row["id"] == card["id"]]
            assert denied["resolution"]["option"] == "deny"
            assert (
                next(row["need"]["closure"]["state"] for row in state["threads"] if row["id"] == covered["id"])
                == "covered"
            )
            assert (
                self.agent.post(
                    self.url + "context/", {"kind": "posthog_access", "text": "feature_flags"}, format="json"
                ).status_code
                == 403
            )
            assert permission(key) == "Deny"
            finish()
            send({"kind": "SetPostHogChanges", "posthog_changes": "allow_all"})
            ask()
            assert active_scopes() == [scope for scope in HOGS_MCP_SCOPES if scope != "feature_flag:write"]
            response = self.agent.post(
                self.url + "context/edit/",
                {"request_id": str(uuid4()), "command": {"kind": "SetPermission", "key": key, "value": "Allow"}},
                format="json",
            )
            assert response.status_code in {400, 403}, response.content
            assert permission(key) == "Deny"
            response = self.agent.post(
                self.url + "context/", {"kind": "posthog_access", "text": "feature_flags"}, format="json"
            )
            assert response.status_code == 403
            send({"kind": "SetPostHogChanges", "posthog_changes": "ask_first"})
            assert permission(key) == "Deny"
            finish()
            ask()
            assert "feature_flag:write" not in active_scopes()
            send({"kind": "SetPermission", "key": key, "value": "Ask"})
            stopped_card = open_access_need()
            turn = self.topic.turns.get(finished_at=None)
            with (
                patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)),
                self.captureOnCommitCallbacks(execute=True),
            ):
                stopped = self.client.post(f"{snapshot_url}threads/{turn.message_id}/stop/")
            assert stopped.status_code == 200 and stopped.json()["status"] == "stopping", stopped.content
            stopped_snapshot = self.client.get(snapshot_url).json()
            assert not stopped_snapshot["state"]["open_requests"]
            state = stopped_snapshot["state"]
            record = next(row["need"]["closure"] for row in state["threads"] if row["id"] == stopped_card["message_id"])
            assert (record["state"], record["reason"]) == ("closed", "the run stopped")
            receipt = send(
                {
                    "kind": "Chat",
                    "need_id": stopped_card["id"],
                    "message_id": str(uuid4()),
                    "task_id": str(uuid4()),
                    "text": "Go ahead",
                },
                "closed",
            )
            assert receipt["closure"] == record
            assert self.client.get(snapshot_url).json() == stopped_snapshot

    def test_topic_lists_and_reads_files_its_board_tasks_saved(self):
        item_id, run_id = uuid4(), uuid4()
        task_id = uuid4()
        BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, topic=self.topic, item_id=item_id, task_id=task_id, run_id=run_id, finished=True
        )
        entry = {
            "id": "ab12",
            "name": "rows.csv",
            "type": "output",
            "size": 7,
            "content_type": "text/csv",
            "storage_path": "x/y",
        }
        run = type("R", (), {"artifacts": [entry], "created_by_id": self.user.pk})()
        raw = type("Raw", (), {"read": lambda self, n, decode_content=True: b"a,b\n1,2\n"})()
        stored = type(
            "Resp",
            (),
            {
                "headers": {"content-type": "text/csv", "content-length": "8"},
                "raw": raw,
                "raise_for_status": lambda self: None,
            },
        )()
        base = f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/artifacts/"
        with (
            patch("products.hogs.backend.board.api.get_task_run", return_value=run),
            patch(
                "products.hogs.backend.board.api.presign_task_run_artifact_download",
                return_value=("http://storage/x", None),
            ),
            patch("products.hogs.backend.board.requests.get", return_value=stored),
        ):
            listed = self.client.get(base)
            fetched = self.client.get(f"{base}{item_id}/{run_id}/ab12")
        assert listed.status_code == 200, listed.content
        assert [(a["name"], a["task"], a["run"]) for a in listed.json()] == [("rows.csv", str(item_id), str(run_id))]
        assert (fetched.status_code, fetched.content) == (200, b"a,b\n1,2\n")

    def test_native_scout_retries_pause_resume_and_report_delivery(self):
        created = self.agent.post(self.url + "scouts/", self.create_body, format="json")
        assert created.status_code == 201, created.content
        result = created.json()
        scout = self.client.get(f"/api/projects/{self.team.pk}/signals/scout/configs/{result['id']}/").json()
        assert (scout["source_product"], scout["source_id"], scout["run_cron_schedule"], scout["enabled"]) == (
            "hogs",
            str(self.topic.pk),
            "0 9 * * *",
            True,
        )
        assert self.agent.post(self.url + "scouts/", self.create_body, format="json").status_code == 200
        assert (
            self.agent.post(
                self.url + "scout_status/", {"scout_id": uuid4(), "enabled": False}, format="json"
            ).status_code
            == 404
        )
        for enabled in (False, False, True):
            response = self.agent.post(
                self.url + "scout_status/", {"scout_id": result["id"], "enabled": enabled}, format="json"
            )
            assert response.status_code == 200, response.content
            assert response.json()["enabled"] is enabled
            if not enabled:
                assert self.agent.post(self.url + "scouts/", self.create_body, format="json").json()["enabled"] is False
        assert len(signals.scouts_for_source(self.team.id, "hogs", str(self.topic.pk))) == 1
        scout_task = api.create_and_run_task(
            team=self.team,
            title="Scout",
            description="Check signups",
            user_id=self.user.pk,
            profile=HOGS,
            start_workflow=False,
        )
        assert scout_task.latest_run
        scout_run_id = scout_task.latest_run.id
        report_id = file_scout_report(
            team_id=self.team.pk,
            scout_id=result["id"],
            task_run_id=scout_run_id,
            title="Signup fell",
            summary="Signup volume fell 25%.",
        )
        data = self.agent.get(self.url).json()["context"]["scouts"]
        assert data[0]["id"] == result["id"]
        assert data[0]["reports"][0]["id"] == str(report_id)
        changes = f"/api/projects/{self.team.pk}/hogs/v1/changes/"
        cache.delete(f"hogs:scouts:{self.team.pk}:{self.user.pk}")
        first = self.client.get(changes).json()
        assert first["topics"][0]["state"]["scouts"] == data
        cache.delete(f"hogs:scouts:{self.team.pk}:{self.user.pk}")
        assert self.client.get(changes, {"cursor": first["cursor"]}).json()["topics"] == []
        self.token.scope = "hogs:read internal_run:read"
        self.token.save(update_fields=["scope"])
        assert self.agent.get(self.url).json()["context"]["scouts"] == []
        assert signals.dismiss_report_from_slack(self.team.pk, str(report_id), user_id=self.user.pk) == "changed"
        assert self.client.get(self.url).json()["context"]["scouts"][0]["reports"] == []

        self.token.scope = " ".join([*HOGS_MCP_SCOPES, "internal_run:read"])
        self.token.save(update_fields=["scope"])
        self.topic.refresh_from_db()
        self.topic.state = snapshot(self.topic)["state"]
        self.topic.state["topic"]["budget"] = {"weekly_usd": 1}
        self.topic.save(update_fields=["state"])
        spent = SimpleNamespace(
            run_id=scout_run_id,
            created_at=timezone.now(),
            cost_microusd=0,
            compute_cost_microusd=1_250_000,
            complete=True,
        )
        chat = SimpleNamespace(
            run_id=self.task_run.id,
            created_at=timezone.now(),
            cost_microusd=0,
            compute_cost_microusd=0,
            complete=True,
        )
        with (
            patch("products.hogs.backend.budget.cache.get_or_set", side_effect=lambda _, load, **kwargs: load()),
            patch(
                "products.hogs.backend.budget.get_task_runs_spend",
                side_effect=lambda *, team_id, run_ids, **kwargs: [
                    row for row in (chat, spent) if row.run_id in run_ids
                ],
            ),
        ):
            enforce_scout_budget(self.topic)
            assert self.topic.state["scout_registry"][result["skill_name"]]["budget_paused"]
            assert not signals.scouts_for_source(self.team.id, "hogs", str(self.topic.pk))[0].enabled
            with self.captureOnCommitCallbacks(execute=True):
                apply_command(self.team.pk, self.user, uuid4(), self.topic.pk, {"kind": "SetBudget", "weekly_usd": 2})
            assert signals.scouts_for_source(self.team.id, "hogs", str(self.topic.pk))[0].enabled
            apply_command(self.team.pk, self.user, uuid4(), self.topic.pk, {"kind": "SetBudget", "weekly_usd": 1})
            enforce_scout_budget(self.topic)
            response = self.client.post(
                self.url + "scout_status/", {"scout_id": result["id"], "enabled": False}, format="json"
            )
            assert response.status_code == 200
            with self.captureOnCommitCallbacks(execute=True):
                apply_command(self.team.pk, self.user, uuid4(), self.topic.pk, {"kind": "SetBudget", "weekly_usd": 2})
            assert not signals.scouts_for_source(self.team.id, "hogs", str(self.topic.pk))[0].enabled
            assert signals.delete_scout_for_source(team=self.team, source_product="hogs", config_id=result["id"])
            enforce_scout_budget(self.topic)
            assert self.topic.state["scout_registry"][result["skill_name"]]["deleted_at"]
            budget = self.client.get(f"/api/projects/{self.team.pk}/hogs/v1/topics/{self.topic.pk}/budget/").json()
            assert (budget["spent_usd"], budget["complete"]) == (1.25, True)

    def test_scout_status_only_controls_scouts_owned_by_the_bound_topic(self):
        other = Topic.objects.for_team(self.team.pk).create(
            team=self.team, owner=self.user, title="Other", mission="Elsewhere"
        )
        foreign = create_source_scout(
            team_id=self.team.id,
            owner_id=self.user.pk,
            source_product="hogs",
            source_id=str(other.pk),
            skill_name="other-topic-scout",
        )
        request = {"scout_id": str(foreign), "enabled": False}
        assert self.agent.post(self.url + "scout_status/", request, format="json").status_code == 404
        assert signals.scouts_for_source(self.team.id, "hogs", str(other.pk))[0].enabled

    def test_only_a_bound_hogs_run_can_create_for_its_own_topic(self):
        other = Topic.objects.for_team(self.team.pk).create(
            team=self.team, owner=self.user, title="Other", mission="Other topic"
        )
        url = f"/api/projects/{self.team.pk}/hogs/topics/{other.pk}/scouts/"
        assert self.agent.post(url, self.create_body, format="json").status_code == 403
        assert self.client.post(self.url + "scouts/", self.create_body, format="json").status_code == 403
        with patch("products.hogs.backend.scouts.authorization.check", return_value=False):
            assert self.agent.post(self.url + "scouts/", self.create_body, format="json").status_code == 403
        with patch.object(UserAccessControl, "check_access_level_for_resource", return_value=False):
            assert self.agent.post(self.url + "scouts/", self.create_body, format="json").status_code == 403
        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        assert self.agent.post(self.url + "scouts/", self.create_body, format="json").status_code == 403
        assert not signals.scouts_for_source(self.team.id, "hogs", str(self.topic.pk))
