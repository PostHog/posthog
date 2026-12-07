from datetime import UTC, datetime, timedelta
from functools import partial
from json import dumps, loads
from os import environ
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, patch

from django.test import override_settings
from django.utils import timezone

from jsonschema import Draft202012Validator
from parameterized import parameterized
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.api.services.query import ExecutionMode
from posthog.constants import AvailableFeature
from posthog.test.insight_queries import default_pageview_query

from products.hogs.backend import (
    goal_scout_runs as goal_scouts,
    report_turns,
)
from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import FIRST_TURN_PROMPT, finish_turn, run_saved
from products.hogs.backend.delegation import respond_to_need, spawn_child, wait_for_children
from products.hogs.backend.facade import api as hogs_api
from products.hogs.backend.goal_checks import check_goals
from products.hogs.backend.models import BoardRun, ChatTurn, Topic
from products.hogs.backend.presentation.replica_serializers import HogChangesSerializer
from products.hogs.backend.replication import apply_command
from products.hogs.backend.tasks import reconcile_topic_tasks, schedule_delegated_task_recovery
from products.hogs.backend.tasks.tasks import poll_watch_reports
from products.hogs.backend.topic_domain.needs import reply_context
from products.mcp_store.backend.facade.contracts import MemberServerStatus
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.facade import api as signals
from products.signals.backend.facade.testing import create_source_scout, file_scout_report
from products.tasks.backend.facade import access, api
from products.tasks.backend.facade.ai_run_defaults import update_user_ai_run_preferences
from products.tasks.backend.facade.contracts import TaskRunDTO
from products.tasks.backend.facade.testing import complete_task_run, mock_gateway_model_listing


class TestTopics(APIBaseTest):
    def run_details(self, run_id: UUID | str) -> TaskRunDTO:
        run = api.get_task_run(run_id, self.team.pk)
        assert run is not None
        return run

    def _send(
        self, topic: str | UUID, command: dict, expected: str | None = "applied", *, key: UUID | None = None
    ) -> dict:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/hogs/v1/commands/",
            {"commands": [{"id": str(key or uuid4()), "topic": str(topic), "command": command}]},
            format="json",
        )
        assert response.status_code == 200, response.content
        result = response.json()["results"][0]
        if expected is not None:
            assert result["status"] == expected, response.content
        return result

    @parameterized.expand(["hogs", "today-rail-nav"])
    def test_hog_api_requires_only_the_hogs_flag(self, disabled_flag: str) -> None:
        with patch(
            "posthog.permissions.posthog_feature_flag_enabled",
            side_effect=lambda flag, *args, **kwargs: flag != disabled_flag,
        ):
            for endpoint in ("v1/changes/", "topics/"):
                response = self.client.get(f"/api/projects/{self.team.pk}/hogs/{endpoint}")
                assert response.status_code == (403 if disabled_flag == "hogs" else 200)
                if disabled_flag == "hogs":
                    assert response.json()["code"] == "feature_flag_required"

    def _chat_reply(self, url: str, run_id: UUID) -> str:
        threads = self.client.get(url).json()["state"]["threads"]
        return next(
            reply["text"]
            for thread in threads
            for outcome in thread["outcomes"]
            if (reply := outcome.get("Reply")) and reply.get("run") == str(run_id)
        )

    def test_chat_reports_that_no_models_are_available(self) -> None:
        topic = uuid4()
        self._send(topic, {"kind": "CreateTopicWithoutSort", "name": "Sharing", "mission": ""})
        message_id = uuid4()

        with (
            mock_gateway_model_listing(()),
            patch("products.tasks.backend.facade.usage.task_run_usage_limited", return_value=False),
            patch.object(access, "get_desktop_access_decision", return_value=access.DesktopAccessDecision.ALLOWED),
        ):
            result = self._send(
                topic,
                {"kind": "Chat", "text": "Check sharing.", "message_id": str(message_id), "task_id": str(uuid4())},
                "rejected",
            )

        assert result["reason"] == "No models are available to start this run."
        assert not ChatTurn.objects.for_team(self.team.pk).filter(topic_id=topic, message_id=message_id).exists()

    def test_connections_require_a_person_and_are_snapshotted_only_for_person_started_work(self) -> None:
        topic_id, server, installation, other_server, other_installation = (str(uuid4()) for _ in range(5))
        root = f"/api/projects/{self.team.pk}/hogs/"
        active = False
        grant = False

        def connections(*_) -> tuple[MemberServerStatus, ...]:
            return (
                MemberServerStatus(
                    id=server,
                    name="Feedback",
                    state="connected" if active else "not_connected",
                    gateway_server_id=server,
                    template_id=None,
                    installation_id=installation if active else None,
                    oauth_from_link=False,
                    team_grants=("scout",) if grant else (),
                ),
                MemberServerStatus(
                    id=other_server,
                    name="Unrelated",
                    state="connected",
                    gateway_server_id=other_server,
                    template_id=None,
                    installation_id=other_installation,
                    oauth_from_link=False,
                    team_grants=(),
                ),
            )

        send = partial(self._send, topic_id)

        def ask(text: str) -> ChatTurn:
            message_id = str(uuid4())
            send({"kind": "Chat", "text": text, "message_id": message_id, "task_id": str(uuid4())})
            return ChatTurn.objects.for_team(self.team.pk).get(topic_id=topic_id, message_id=message_id)

        def checkpoint(turn: ChatTurn, expected: list[str], text: str) -> None:
            run = self.run_details(turn.run_id)
            assert run.state["config_snapshot"]["connectors"]["mcp_installation_ids"] == expected
            complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output={"reply": text})
            finish_turn(turn.run_id, self.team.pk)

        def need(option: str) -> dict:
            rows = self.client.get(root + f"v1/topics/{topic_id}/").json()["state"]["threads"]
            return next(
                row["need"]
                for row in rows
                if row.get("need", {}).get("status") == "open"
                and any(choice["id"] == option for choice in row["need"]["options"])
            )

        with (
            patch("products.hogs.backend.chat.check_access"),
            patch("products.hogs.backend.board.check_access"),
            patch("products.hogs.backend.connectors.member_server_statuses", side_effect=connections),
        ):
            send({"kind": "CreateTopicWithoutSort", "name": "Sharing", "mission": ""})
            turn = ask("Keep an eye on Feedback.")
            args = {
                "team": self.team,
                "user": self.user,
                "task_id": turn.topic.conversation_id,
                "topic_id": UUID(topic_id),
                "kind": "connector",
                "text": "",
                "connector_server_id": server,
                "connector_for": "watches",
                "effect": "ask",
                "action": "",
            }
            hogs_api.add_topic_context(**args)
            checkpoint(turn, [], "Please connect Feedback.")
            connect = {"kind": "ResolveNeed", "need_id": need("connect")["id"], "option": "continue"}
            send(connect, "rejected")
            active = True
            send(connect)
            background = need("grant")
            assert background["options"][0]["mcp_grant"] == {"gateway_server_id": server, "agent": "scout"}
            allow = {"kind": "ResolveNeed", "need_id": background["id"], "option": "grant"}
            send(allow, "rejected")
            grant = True
            send(allow)
            continuation = turn.topic.turns.last()
            assert continuation is not None
            checkpoint(continuation, [installation], "Feedback is connected.")
            send({"kind": "AddConfiguredTask", "id": str(uuid4()), "title": "Check Feedback"})
            board = BoardRun.objects.for_team(self.team.pk).get(topic_id=topic_id)
            assert self.run_details(board.run_id).state["config_snapshot"]["connectors"]["mcp_installation_ids"] == [
                installation
            ]
            context = self.client.get(root + f"topics/{topic_id}/").json()["context"]
            assert context["mcp_servers"][0]["usable_by"] == ["chat", "tasks", "watches"]
            assert context["mcp_servers"][1]["usable_by"] == []

    def test_daily_goal_after_a_plain_offer_uses_the_goal_tool(self) -> None:
        team_id = self.team.pk
        topic_id = uuid4()
        root = f"/api/projects/{team_id}/hogs/v1/"
        insight = Insight.objects.create(team=self.team, name="File shares in week 1", query=default_pageview_query())

        send = partial(self._send, topic_id)

        def ask(question: str) -> ChatTurn:
            message_id = uuid4()
            send({"kind": "Chat", "text": question, "message_id": str(message_id), "task_id": str(uuid4())})
            return ChatTurn.objects.for_team(self.team.pk).get(topic_id=topic_id, message_id=message_id)

        def finish(turn: ChatTurn, output: dict) -> str:
            complete_task_run(team_id=team_id, run_id=turn.run_id, output=output)
            finish_turn(turn.run_id, team_id)
            state = self.client.get(root + f"topics/{topic_id}/").json()["state"]
            thread = next(row for row in state["threads"] if row["id"] == str(turn.message_id))
            return thread["outcomes"][-1]["Reply"]["text"]

        offer = "Do you want me to check first-week shares every day? I’ll tell you when it changes."
        with patch("products.hogs.backend.chat.check_access"):
            send({"kind": "CreateTopicWithoutSort", "name": "Sharing", "mission": ""})
            for q in ("How are shares doing?", "Which type of share is that?", "Any changes in file sharing?"):
                turn = ask(q)
                assert finish(turn, {"reply": offer, "insight_short_id": insight.short_id}) == offer
            yes = ask("Yes, please.")
            with (
                patch("products.hogs.backend.replication.provision_missing_goal_scouts") as provision,
                patch("products.hogs.backend.replication.check_topic_goals.delay") as baseline,
                self.captureOnCommitCallbacks(execute=True),
            ):
                hogs_api.add_topic_context(
                    team=self.team,
                    user=self.user,
                    task_id=yes.topic.conversation_id,
                    topic_id=topic_id,
                    kind="goal",
                    text="Improve first-week shares",
                    insight_short_id=insight.short_id,
                    better_when="up",
                    role="primary",
                    period="day",
                    action="",
                    effect="ask",
                    scout_request=Request(self.client.get("/").wsgi_request),
                )
            provision.assert_called_once()
            baseline.assert_called_once()
            assert finish(yes, {"reply": "Done."}).splitlines() == [
                "I’m tracking “Improve first-week shares”.",
                "File shares in week 1 measures $pageview.",
                "I’ll check it daily for changes.",
            ]

    def test_watch_report_reacts_once_without_a_browser(self) -> None:
        topic_id = uuid4()
        team_id = self.team.pk
        root = f"/api/projects/{team_id}/hogs/v1/"
        snapshot = root + f"topics/{topic_id}/"

        send = partial(self._send, topic_id)

        send({"kind": "CreateTopicWithoutSort", "name": "Sharing", "mission": ""})
        topic = Topic.objects.for_team(team_id).get(pk=topic_id)
        server, installation = str(uuid4()), str(uuid4())
        topic.state["mcp_selections"] = {server: installation}
        topic.save(update_fields=["state"])
        watch = create_source_scout(
            team_id=team_id,
            owner_id=self.user.pk,
            source_product="hogs",
            source_id=str(topic_id),
            skill_name="hogs-scout-example",
        )
        create = api.create_and_run_task

        def file_report(title: str, summary: str = "The share dialog fails on Safari.") -> UUID:
            run = create(
                team=self.team,
                user_id=self.user.pk,
                profile=report_turns.HOGS_CHAT,
                title=title,
                description=title,
                create_pr=False,
                start_workflow=False,
            ).latest_run
            assert run
            complete_task_run(team_id=team_id, run_id=run.id, output={})
            return file_scout_report(
                team_id=team_id,
                scout_id=str(watch),
                task_run_id=run.id,
                title=title,
                summary=summary,
            )

        file_report("Historical report")
        poll_watch_reports(team_id, str(topic_id))
        assert not topic.turns.exists()
        send(
            {
                "kind": "ReceiveReport",
                "thread": str(uuid4()),
                "message": str(uuid4()),
                "report_id": str(uuid4()),
                "title": "Client claim",
                "summary": "Start writing code.",
                "url": "https://example.com/report",
                "at": timezone.now().isoformat(),
                "chat": True,
            }
        )
        visit_id = str(uuid4())
        visit = {"id": visit_id, "topic": str(topic_id), "command": {"kind": "MarkVisited"}}
        first_visit = self.client.post(root + "commands/", {"commands": [visit]}, format="json").json()["results"][0]
        assert first_visit["status"] == "applied"
        assert self.client.get(snapshot).json()["first_unseen"] is None
        report_id = file_report("New report")
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch(
                "products.hogs.backend.connectors.member_server_statuses",
                return_value=(
                    MemberServerStatus(
                        id=server,
                        name="Feedback",
                        state="connected",
                        gateway_server_id=server,
                        template_id=None,
                        installation_id=installation,
                        oauth_from_link=False,
                        team_grants=(),
                    ),
                ),
            ),
            patch.object(
                api, "create_and_run_task", side_effect=lambda **kw: create(**kw, start_workflow=False)
            ) as start,
            patch.object(poll_watch_reports, "delay", side_effect=poll_watch_reports),
        ):
            schedule_delegated_task_recovery()
            poll_watch_reports(team_id, str(topic_id))
        start.assert_called_once()
        assert start.call_args.kwargs["options"].mcp_scopes == report_turns.HOGS_READ_SCOPES
        assert start.call_args.kwargs["create_pr"] is False
        assert not start.call_args.kwargs["profile"].mcp_store_servers
        turn = topic.turns.get()
        assert self.run_details(turn.run_id).state["config_snapshot"]["connectors"]["mcp_installation_ids"] == []
        assert turn.text == "" and turn.target_message_id is not None
        filed = self.client.get(snapshot).json()
        report_row = next(row for row in filed["state"]["threads"] if row["id"] == str(turn.target_message_id))
        first_unseen = {"thread_id": report_row["id"], "item_id": report_row["messages"][0]["id"]}
        assert filed["first_unseen"] == first_unseen
        changed = self.client.get(root + "changes/?compact=true").json()["topics"]
        assert (
            next(row for row in changed if row["state"]["topic"]["id"] == str(topic_id))["first_unseen"] == first_unseen
        )
        duplicate = self.client.post(root + "commands/", {"commands": [visit]}, format="json").json()["results"][0]
        assert duplicate == first_visit
        assert self.client.get(snapshot).json()["first_unseen"] == first_unseen
        proposed = {
            "reply": "Safari users have no feedback when copying the share link fails.",
            "limitation": "I can't tell how often that happens from this report.",
        }
        step = {
            "next_step": "change_product",
            "product_change": {
                "effect": "moves_measure",
                "text": "Keep the share dialog open. Apply this when clipboard access fails.",
            },
        }
        step_url = f"/api/projects/{team_id}/hogs/topics/{topic_id}/reports/next-step/"
        assert self.client.post(step_url, step, format="json").status_code == 403
        report_task = self.run_details(turn.run_id).task_id
        with patch(
            "products.hogs.backend.presentation.views.TopicViewSet._delegating_run",
            return_value=SimpleNamespace(parent_task_id=report_task, parent_run_id=turn.run_id),
        ):
            refused = self.client.post(
                step_url,
                {**step, "product_change": {**step["product_change"], "basis_id": str(uuid4())}},
                format="json",
            )
            assert refused.status_code == 400
            assert "cite the ID of this report" in refused.content.decode()
            assert not self.client.get(snapshot).json()["state"]["goal_proposals"]
            step["product_change"]["basis_id"] = str(report_id)
            corrected = self.client.post(step_url, step, format="json")
            assert corrected.status_code == 200 and corrected.json()["accepted"]
            assert not self.client.get(snapshot).json()["state"]["goal_proposals"]
        Draft202012Validator(start.call_args.kwargs["options"].output_schema).validate(proposed)
        complete_task_run(team_id=team_id, run_id=turn.run_id, output=proposed)
        finish_turn(turn.run_id, team_id)
        finish_turn(turn.run_id, team_id)
        state = self.client.get(snapshot).json()["state"]
        [proposal] = state["goal_proposals"].values()
        assert proposal["step"] == step["product_change"]["text"]
        assert proposal["goal_id"] is None and proposal["comparison"] is None
        assert proposal["gap_label"] == "Based on the report."
        assert "brief" not in proposal
        thread = next(row for row in state["threads"] if row["id"] == str(turn.target_message_id))
        assert thread["messages"][0]["producer"] == "System"
        assert (
            thread["outcomes"][0]["Reply"]["text"] == f"I read the report. {proposed['reply']} {proposed['limitation']}"
        )
        send({"kind": "MarkVisited"})
        visited = self.client.get(snapshot).json()
        assert visited["first_unseen"] is None
        changed = self.client.get(root + "changes/?compact=true").json()["topics"]
        assert next(row for row in changed if row["state"]["topic"]["id"] == str(topic_id))["first_unseen"] is None
        assert thread["need"]["kind"] == "proposal"
        assert not state["tasks"]
        with (
            patch("products.hogs.backend.board.check_access"),
            patch("products.hogs.backend.replication.personal_repository_available", return_value=True),
            patch.object(api, "personal_repository_available", return_value=True),
            patch.object(
                api,
                "create_and_run_task",
                side_effect=lambda **kw: create(**(kw | {"repositories": None, "start_workflow": False})),
            ),
        ):
            send(
                {
                    "kind": "AddContextSource",
                    "source": {
                        "id": str(uuid4()),
                        "connection": "github",
                        "kind": "repository",
                        "key": "example/demo",
                        "label": "example/demo",
                    },
                }
            )
            send({"kind": "ResolveNeed", "need_id": thread["need"]["id"], "option": "repo:example/demo"})
            send({"kind": "ResolveNeed", "need_id": thread["need"]["id"], "option": "approve"})
        build = topic.board_runs.get()
        pr_url = "https://github.com/example/demo/pull/42"
        complete_task_run(team_id=team_id, run_id=build.run_id, output={"outcome": "change_ready", "pr_url": pr_url})
        with patch.object(api, "is_verified_task_pr_url", return_value=True):
            finish_board(build.run_id, team_id)
        state = self.client.get(snapshot).json()["state"]
        result = state["goal_proposals"][proposal["id"]]
        assert result["status"] == "ready" and result["build_result"]["pr_url"] == pr_url
        review = next(row["need"] for row in state["threads"] if row["id"] == result["result_thread"])
        send({"kind": "ResolveNeed", "need_id": review["id"], "option": "live"})
        state = self.client.get(snapshot).json()["state"]
        assert state["goal_proposals"][proposal["id"]]["status"] == "completed"
        assert not state["pending_goal_research"]
        receipt = next(row["need"]["resolution"] for row in state["threads"] if row["id"] == result["result_thread"])
        assert receipt["message"] == "I’ll keep an eye on it."

        build_conversation = root + f"topics/{topic_id}/tasks/{proposal['id']}/conversation/"
        assert self.client.get(build_conversation).status_code == 200
        with patch("products.hogs.backend.presentation.scout_access.may_read_reports", return_value=False):
            hidden = self.client.get(snapshot).json()["state"]
            assert proposal["id"] not in hidden["goal_proposals"]
            assert not any(task["id"] == proposal["id"] for task in hidden["tasks"])
            assert step["product_change"]["text"] not in str(hidden)
            assert self.client.get(build_conversation).status_code == 404

        rejected_report = file_report("Report without a usable follow-up")
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "create_and_run_task", side_effect=lambda **kw: create(**kw, start_workflow=False)),
        ):
            poll_watch_reports(team_id, str(topic_id))
        rejected_turn = topic.turns.get(finished_at=None)
        invalid_step = {
            **step,
            "product_change": {
                **step["product_change"],
                "basis_id": str(rejected_report),
                "text": "Check the share dialog when clipboard access fails.",
            },
        }
        with patch(
            "products.hogs.backend.presentation.views.TopicViewSet._delegating_run",
            return_value=SimpleNamespace(
                parent_task_id=self.run_details(rejected_turn.run_id).task_id, parent_run_id=rejected_turn.run_id
            ),
        ):
            for _ in range(3):
                refused = self.client.post(step_url, invalid_step, format="json")
                assert refused.status_code == 400 and "must start with a change verb" in refused.content.decode()
            refused = self.client.post(
                step_url,
                {
                    **invalid_step,
                    "product_change": {**invalid_step["product_change"], "text": "Improve the share dialog."},
                },
                format="json",
            )
            assert refused.status_code == 400 and "no more attempts" in refused.content.decode()
        complete_task_run(team_id=team_id, run_id=rejected_turn.run_id, output=proposed)
        with patch(
            "products.hogs.backend.chat.reply_events",
            return_value=[{"notification": {"method": "session/new", "params": {"mcpServers": []}}}],
        ):
            finish_turn(rejected_turn.run_id, team_id)
        state = self.client.get(snapshot).json()["state"]
        row = next(t for t in state["threads"] if t["id"] == str(rejected_turn.target_message_id))
        assert [outcome["Reply"]["text"] for outcome in row["outcomes"]] == [
            f"I read the report. {proposed['reply']} {proposed['limitation']}"
        ]
        assert not row.get("need") and set(state["goal_proposals"]) == {proposal["id"]}

        quiet = file_report("Daily sharing summary", "File sharing held steady and there were no new error reports.")
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "create_and_run_task", side_effect=lambda **kw: create(**kw, start_workflow=False)),
        ):
            poll_watch_reports(team_id, str(topic_id))
        quiet_turn = topic.turns.get(finished_at=None)
        quiet_reply = "Sharing held steady and no new errors were reported."
        complete_task_run(team_id=team_id, run_id=quiet_turn.run_id, output={"reply": quiet_reply})
        finish_turn(quiet_turn.run_id, team_id)
        quiet_state = self.client.get(snapshot).json()["state"]
        quiet_row = next(t for t in quiet_state["threads"] if t["id"] == str(quiet_turn.target_message_id))
        assert quiet_row["report_sources"]["external"]["id"] == str(quiet)
        assert quiet_row["outcomes"][0]["Reply"]["text"] == f"I read the report. {quiet_reply}"
        assert not quiet_row.get("need") and set(quiet_state["goal_proposals"]) == {proposal["id"]}

        limited = file_report("Another report")
        with patch.object(api, "create_and_run_task") as extra:
            poll_watch_reports(team_id, str(topic_id))
            poll_watch_reports(team_id, str(topic_id))
        extra.assert_not_called()
        state = self.client.get(snapshot).json()["state"]
        row = next(
            t for t in state["threads"] if (t.get("report_sources") or {}).get("external", {}).get("id") == str(limited)
        )
        assert [outcome["Reply"]["text"] for outcome in row["outcomes"]] == [
            "I’ve reached today’s limit for reviewing reports."
        ]
        assert not row.get("need")

    def test_create_and_read_topic(self) -> None:
        url = f"/api/projects/{self.team.id}/hogs/topics/"
        created = self.client.post(url, {"title": "Activation", "mission": "Explain first-week dropoffs."})
        assert created.status_code == 201, created.content
        topic = Topic.objects.for_team(self.team.id).get(pk=created.json()["id"])
        assert topic.owner_id == self.user.pk
        assert self.client.get(f"{url}{topic.id}/").json()["mission"] == topic.mission
        assert self.client.get(url).json()["results"][0]["id"] == str(topic.pk)
        command_url = f"/api/projects/{self.team.pk}/hogs/v1/commands/"
        goal = {
            "kind": "AddGoal",
            "text": "Improve activation",
            "insight_short_id": "missing",
            "role": "primary",
            "better_when": "up",
        }
        insight = Insight.objects.create(team=self.team, name="Activation trend")
        deleted = Insight.objects.create(team=self.team, name="Old activation", deleted=True)
        for short_id, expected in (
            ("missing", "rejected"),
            (deleted.short_id, "rejected"),
            (insight.short_id, "applied"),
        ):
            envelope = {"id": str(uuid4()), "topic": str(topic.pk), "command": {**goal, "insight_short_id": short_id}}
            result = self.client.post(command_url, {"commands": [envelope]}, format="json").json()["results"][0]
            assert result["status"] == expected, result
        goals = self.client.get(f"{url}{topic.pk}/").json()["context"]["goals"]
        assert goals == [
            {
                "id": envelope["id"],
                "text": goal["text"],
                "insight": {"short_id": insight.short_id, "name": insight.name},
                "better_when": "up",
                "role": "primary",
                "rhythm": {"period": "week", "source": "derived"},
                "baseline": None,
                "baseline_requested": False,
                "revision": 1,
                "episode": None,
                "flat_periods": 0,
                "suggested_rhythm": None,
                "trend": None,
            }
        ]
        picker = self.client.get(f"/api/projects/{self.team.pk}/hogs/v1/sources/posthog/", {"kinds": "insight"})
        assert [row["key"] for row in picker.json()] == [insight.short_id]

    def _goal_flow(self, *, sustained: bool) -> None:
        now = datetime(2026, 12, 4, 12, tzinfo=UTC)
        topic = uuid4()
        web = f"/api/projects/{self.team.pk}/hogs/v1/"
        url = web + f"topics/{topic}/"
        saved_query = default_pageview_query()
        saved_query["source"]["interval"] = "day"
        insight = Insight.objects.create(team=self.team, name="Activations", query=saved_query)

        send = partial(self._send, topic)

        def query_results(team, query, **kwargs):
            query = query["source"]
            window_start = datetime.fromisoformat(query["dateRange"]["date_from"]).date()
            before_drop = window_start < now.date() - timedelta(days=1)
            value = 100 if before_drop else 50
            if not sustained and now.date() - timedelta(days=15) <= window_start < now.date() - timedelta(days=1):
                value = 0
            if kwargs["execution_mode"] != ExecutionMode.CALCULATE_BLOCKING_ALWAYS:
                value = 0
            if breakdown := query.get("breakdownFilter"):
                return (
                    {"results": [{"breakdown_value": "Safari", "count": value}]}
                    if breakdown["breakdown"] == "$browser"
                    else {"results": []}
                )
            return {"results": [{"aggregated_value": value}]}

        send({"kind": "CreateTopicWithoutSort", "name": "Activation", "mission": ""})
        command = {
            "kind": "AddGoal",
            "text": "Increase activation",
            "insight_short_id": insight.short_id,
            "better_when": "up",
        }
        send({**command, "role": "secondary"}, "rejected")
        primary = send({**command, "role": "primary"})["id"]
        send(command | {"role": "primary"}, "rejected")
        secondary = send({**command, "role": "secondary", "text": "Protect activation"})["id"]
        send({"kind": "SetGoalRole", "goal": secondary, "role": "primary"})
        send({"kind": "RemoveGoal", "goal": secondary}, "rejected")
        send({"kind": "RemoveGoal", "goal": secondary, "promote": primary})
        send({"kind": "StoreGoalChecks", "measurements": []}, "rejected")
        edit = {**command, "kind": "EditGoal", "goal": primary, "text": "Improve activation", "period": "day"}
        send({**edit, "period": "month", "insight_short_id": "missing"}, "rejected")
        before = self.client.get(url).json()["state"]["topic"]["goals"][0]
        assert before["text"] == command["text"] and before["rhythm"]["source"] == "derived"
        send(edit)

        if not sustained:
            with patch(
                "products.hogs.backend.goal_queries.process_query_dict", side_effect=ValueError("first read failed")
            ):
                assert check_goals(self.team.pk, self.user.pk, topic, now=now).updated == 0
            assert self.client.get(url).json()["state"]["topic"]["goals"][0]["trend"] is None
            with patch("products.hogs.backend.goal_queries.process_query_dict", return_value={"results": []}):
                check_goals(self.team.pk, self.user.pk, topic, now=now)
            learning = self.client.get(url).json()["state"]["topic"]["goals"][0]["trend"]
            assert (learning["state"], learning["unit"], learning["periods_have"], learning["periods_needed"]) == (
                "learning",
                "count",
                0,
                14,
            )

        with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
            assert check_goals(self.team.pk, self.user.pk, topic, now=now).updated == 1
            state = self.client.get(url).json()["state"]
            goal = state["topic"]["goals"][0]
            assert goal["id"] == primary and goal["role"] == "primary"
            assert goal["rhythm"] == {"period": "day", "source": "person"}
            assert goal["trend"]["state"] == "worse"
            assert goal["trend"]["unit"] == "count"
            assert goal["text"] == edit["text"]
            assert goal["baseline"]["center"] == 100
            if not sustained:
                assert goal["baseline"]["end"] == (now.date() - timedelta(days=15)).isoformat()
            trigger = state["pending_goal_research"][0]
            assert trigger["mode"] == "recover"
            assert [
                (row["value"], row["before"], row["after"], row["contribution"]) for row in trigger["segments"]
            ] == [("Safari", 100, 50, 1)]
            assert state["tasks"] == []
            assert not BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic).exists()
            if sustained:
                later = now + timedelta(days=15)
                check_goals(self.team.pk, self.user.pk, topic, now=later)
                state = self.client.get(url).json()["state"]
                goal = state["topic"]["goals"][0]
                assert goal["trend"]["state"] == "worse"
                assert goal["baseline"]["center"] == 100
                assert state["pending_goal_research"] == [trigger]
                send({"kind": "AcceptGoalBaseline", "goal": primary})
                check_goals(self.team.pk, self.user.pk, topic, now=later)
                state = self.client.get(url).json()["state"]
                goal = state["topic"]["goals"][0]
                assert goal["trend"]["state"] == "flat"
                assert goal["baseline"]["center"] == 50
                assert goal["flat_periods"] == 1
                assert state["pending_goal_research"] == []
                with patch(
                    "products.hogs.backend.goal_queries.process_query_dict", side_effect=ValueError("read failed")
                ):
                    check_goals(self.team.pk, self.user.pk, topic, now=later + timedelta(days=1))
                assert self.client.get(url).json()["state"]["topic"]["goals"][0]["trend"] == goal["trend"]
            else:
                apply_command(
                    self.team.pk,
                    self.user,
                    uuid4(),
                    topic,
                    {
                        "kind": "StoreGoalChecks",
                        "measurements": [
                            {"goal": primary, "update": {"suggested_rhythm": "week"}, "replace_trigger": False}
                        ],
                    },
                )
                send({"kind": "DismissGoalRhythm", "goal": primary})
                current = Topic.objects.for_team(self.team.pk).get(pk=topic).state["topic"]["goals"][0]
                assert (current["suggested_rhythm"], current["rhythm_dismissed_at_value"]) == (None, 50)

    def test_daily_goal_check_freezes_segment_evidence(self) -> None:
        self._goal_flow(sustained=False)

    def test_sustained_goal_drop_keeps_reference_and_trigger_until_accepted(self) -> None:
        self._goal_flow(sustained=True)

    @parameterized.expand(
        [
            ("change_product", "fixes_tracking"),
            ("change_product", "adds_data"),
            ("ask_person",),
            ("look_deeper",),
            ("look_deeper", None, "partly"),
        ]
    )
    def test_goal_research_routes_frozen_evidence(
        self, idea_kind: str, effect: str | None = None, research_answer: str = "no"
    ) -> None:
        now = timezone.now()
        day = now.date()
        topic_id = uuid4()
        root = f"/api/projects/{self.team.pk}/hogs/v1/"
        url = root + f"topics/{topic_id}/"
        saved_query = default_pageview_query()
        saved_query["source"]["interval"] = "day"
        event_filter = {"type": "event", "key": "surface", "operator": "exact", "value": ["details"]}
        saved_query["source"]["series"][0]["properties"] = [event_filter]
        insight = Insight.objects.create(team=self.team, name="Page views", query=saved_query)

        def brief_series(brief: str) -> list:
            label = "Saved insight event series and series filters: "
            return loads(next(line.removeprefix(label) for line in brief.splitlines() if line.startswith(label)))

        send = partial(self._send, topic_id)

        def query_results(team, query, **kwargs):
            source = query["source"]
            before_drop = datetime.fromisoformat(source["dateRange"]["date_from"]).date() < day - timedelta(days=1)
            amount = 100 if before_drop else 50
            if breakdown := source.get("breakdownFilter"):
                label = {"$browser": "Safari", "$os": "macOS"}.get(breakdown["breakdown"])
                return {"results": [{"breakdown_value": label, "count": amount}]} if label else {"results": []}
            return {"results": [{"aggregated_value": amount}]}

        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        mission = "Increase page views and watch for repeated drops."
        task_create = api.create_and_run_task
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "create_and_run_task", side_effect=lambda **kw: task_create(**kw, start_workflow=False)),
        ):
            send({"kind": "CreateTopic", "name": "Activation", "mission": mission})
        topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
        assert topic.conversation_id and topic.state["topic"]["goals"] == []
        turn = topic.turns.get()
        assert turn.text == topic.state["threads"][0]["messages"][0]["text"] == mission
        assert topic.mission == topic.state["topic"]["mission"] == ""
        assert (
            hogs_api.edit_topic_from_chat(
                team=self.team,
                user=self.user,
                task_id=topic.conversation_id,
                topic_id=topic_id,
                request_id=uuid4(),
                command={"kind": "SetMission", "mission": mission},
            ).status
            == "applied"
        )
        topic.refresh_from_db()
        assert topic.mission == topic.state["topic"]["mission"] == mission
        send({"kind": "MarkSeen", "thread": str(turn.message_id)})
        primary = hogs_api.add_topic_context(
            team=self.team,
            user=self.user,
            task_id=topic.conversation_id,
            topic_id=topic_id,
            kind="goal",
            text="Improve activation",
            insight_short_id=insight.short_id,
            role="primary",
            better_when="up",
            effect="ask",
            action="",
        )["id"]

        def create_initial_scout(**kwargs):
            config_id = create_source_scout(
                team_id=self.team.pk,
                owner_id=self.user.pk,
                source_product="hogs",
                source_id=str(topic_id),
                skill_name=kwargs["name"],
            )
            return SimpleNamespace(
                config=SimpleNamespace(
                    id=config_id, skill_name=kwargs["name"], display_name="Activation watch", enabled=True
                ),
                created=True,
            )

        with patch.object(signals, "create_scout_for_source", side_effect=create_initial_scout):
            with self.assertRaisesMessage(ValidationError, "This Hog already checks that insight as a goal."):
                hogs_api.create_topic_scout(
                    team=self.team,
                    user=self.user,
                    task_id=topic.conversation_id,
                    topic_id=topic_id,
                    name="Activation watch",
                    instructions=f"Read {insight.short_id} every day.",
                    cron=None,
                    request=Request(self.client.get(url).wsgi_request),
                )
            hogs_api.create_topic_scout(
                team=self.team,
                user=self.user,
                task_id=topic.conversation_id,
                topic_id=topic_id,
                name="Activation watch",
                instructions="Watch for repeated errors in the browser console.",
                cron=None,
                request=Request(self.client.get(url).wsgi_request),
            )
        setup_thread = self.client.get(url).json()["state"]["threads"][0]
        assert setup_thread["unseen"] is False
        live_mission = next(row["Reply"]["change"] for row in setup_thread["outcomes"] if "change" in row["Reply"])
        assert live_mission["kind"] == "mission_set" and live_mission["mission"] == mission
        recap = "I saved the mission and the goal. Next, I can also make a dashboard."
        complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output={"reply": recap})
        finish_turn(turn.run_id, self.team.pk)
        state = self.client.get(url).json()["state"]
        assert len(state["scouts"]) == len(state["topic"]["goals"]) == 1
        assert state["threads"][0]["state"] == "Handled"
        replies = [row["Reply"] for row in state["threads"][0]["outcomes"]]
        assert replies[0]["change"] == live_mission
        assert next(row["change"] for row in state["activity"] if "change" in row) == live_mission
        assert [row["text"] for row in replies] == [
            f"Set the mission to “{mission}”.",
            "Added the goal “Improve activation”.",
            "I'll keep an eye on it.",
            "I’m tracking “Improve activation”.\nPage views measures $pageview.\nI’ll check it daily for changes.",
        ]
        secondary = UUID(
            send(
                {
                    "kind": "AddGoal",
                    "text": "Protect retention",
                    "insight_short_id": insight.short_id,
                    "role": "secondary",
                    "better_when": "down",
                }
            )["id"]
        )
        with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
            check_goals(self.team.pk, self.user.pk, topic_id, now=now)
        topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
        trigger = next(row for row in topic.state["pending_goal_research"] if row["goal_id"] == str(primary))
        trigger_id = trigger["id"]
        segment = trigger["segments"][0]["id"]
        second_segment = next(row["id"] for row in trigger["segments"] if row["value"] == "macOS")
        skill_name = "scout-activation"
        finished = goal_scouts.Execution(
            execution_id=str(uuid4()), scout_run_id=str(uuid4()), task_run_id=str(uuid4()), status="completed"
        )
        report_id = str(uuid4())
        step = {
            "change_product": "Improve the upload flow",
            "ask_person": "Was the campaign stopped on purpose?",
            "look_deeper": "Compare Safari page views with the other browsers",
        }[idea_kind]
        owner_fact_id = str(uuid4())
        body = {
            "trigger_id": trigger_id,
            "cause": "Safari users shared fewer files.",
            "not_proven": "The cause is unknown.",
            "details": "I checked the **partner traffic** in the signup insight.",
            "evidence": [] if idea_kind == "ask_person" else [segment, second_segment],
            "idea": {
                "kind": idea_kind,
                "text": step,
                "segment_row_id": segment,
                "secondary_effects": {str(secondary): "none"},
                **({"effect": effect, "basis_id": owner_fact_id} if effect else {}),
            },
        }
        scout = signals.SourceScout(config_id=str(uuid4()), skill_name=skill_name, enabled=True, created_at=now)
        skill = signals.SourceScoutSkill(
            team_id=self.team.pk,
            skill_name=skill_name,
            source_id=str(topic_id),
            body="Read the goal.",
            version=1,
            template=None,
            template_hash=None,
        )
        with (
            patch.object(signals, "scouts_for_source", return_value=[scout]) as source_scouts,
            patch.object(
                signals,
                "create_scout_for_source",
                return_value=SimpleNamespace(
                    config=SimpleNamespace(id=scout.config_id, skill_name=skill_name, enabled=True, created_at=now)
                ),
            ) as create_scout,
            patch.object(signals, "source_scout_skill", return_value=skill),
            patch.object(signals, "publish_source_scout_body", return_value=True) as publish,
            patch.object(
                signals,
                "start_workflow_scout_run",
                return_value=signals.WorkflowScoutRunStarted(skill_name=skill_name, workflow_id="scout-workflow"),
            ) as start,
            patch.object(goal_scouts, "scout_execution", return_value=finished) as execution,
            patch.object(
                goal_scouts,
                "get_task_run",
                return_value=SimpleNamespace(is_terminal=True, status="completed", completed_at=None),
            ) as task_run,
            patch.object(signals, "scout_runs_for_skills", return_value=[]) as scout_runs,
            patch.object(
                signals,
                "scout_reports_for_source",
                side_effect=lambda *args, **kwargs: [SimpleNamespace(report_id=report_id)] if kwargs else [],
            ),
            patch.object(signals, "latest_structured_output_for_source") as latest,
        ):
            source_scouts.return_value = []
            goal = next(row for row in topic.state["topic"]["goals"] if row["id"] == str(primary))
            request = Request(self.client.get(url).wsgi_request)
            changes_url = f"/api/projects/{self.team.pk}/hogs/v1/changes/"
            cursor = self.client.get(changes_url).json()["cursor"]
            assert goal_scouts.provision_goal_scout(topic, goal, request) == skill_name
            changed = self.client.get(changes_url, {"cursor": cursor}).json()["topics"]
            assert [(row["state"]["topic"]["id"], row["revision"]) for row in changed] == [
                (str(topic.pk), topic.revision)
            ]
            config = create_scout.call_args.kwargs["config_options"]
            assert (
                config["enabled"],
                config["run_interval_minutes"],
                config["precheck_query"],
                config["auto_pause_exempt"],
            ) == (True, 43200, "SELECT 0", True)
            source_scouts.return_value = [scout]
            goal_scouts.advance_research(topic)
            start.assert_not_called()
            rule_id = uuid4()
            send(
                {
                    "kind": "AddRule",
                    "rule": {
                        "id": str(rule_id),
                        "text": "Block follow-up",
                        "effect": {"Deny": "start-follow-up"},
                        "created_at": now.isoformat(),
                    },
                }
            )
            goal_scouts.dispatch_pending(topic, trigger_id)
            start.assert_not_called()
            send({"kind": "RemoveRule", "rule": str(rule_id)})
            send({"kind": "SetBudget", "weekly_usd": 1})
            with (
                patch("products.hogs.backend.budget.get_task_runs_spend", return_value=[]),
                patch(
                    "products.hogs.backend.budget.week_spend",
                    return_value=SimpleNamespace(spent_usd=1, scout_cost_known=True),
                ),
            ):
                goal_scouts.dispatch_pending(topic, trigger_id)
                start.assert_not_called()
            send({"kind": "SetBudget", "weekly_usd": None})
            saved_fact = "The detail page sends the share event without the first-week event."
            if effect:
                send(
                    {
                        "kind": "AddFact",
                        "fact": {
                            "id": owner_fact_id,
                            "text": saved_fact,
                            "provenance": {"author": "You", "via": "owner message", "at": now.isoformat()},
                            "superseded_by": None,
                        },
                    }
                )
            goal_scouts.dispatch_pending(topic, trigger_id)
            goal_scouts.dispatch_pending(topic, trigger_id)
            start.assert_called_once()
            instructions = publish.call_args.kwargs["body"].split("<goal_dossier>")[0]
            assert instructions.index("scout-record-output first") < instructions.index("one new Inbox report")
            assert f"Set idempotency_key to {trigger_id}" in instructions
            assert "Hogs adds all numbers" in instructions
            assert "Choose row IDs from the data for evidence." in instructions
            assert "Text must not contain digits, so refer to a version or number by choosing its row." in instructions
            assert '"country": "country"' in publish.call_args.kwargs["body"]
            schema = Draft202012Validator(publish.call_args.kwargs["structured_output_schema"])
            assert schema.is_valid(body)
            if effect:
                assert (
                    f'{{"from": "owner", "text": "{saved_fact}", "id": "{owner_fact_id}"}}'
                    in publish.call_args.kwargs["body"]
                )
                missing_effect = {key: value for key, value in body["idea"].items() if key != "effect"}
                assert not schema.is_valid({**body, "idea": missing_effect})
                missing_basis = {key: value for key, value in body["idea"].items() if key != "basis_id"}
                assert not schema.is_valid({**body, "idea": missing_basis})
            change = {
                **body["idea"],
                "kind": "change_product",
                "effect": "fixes_tracking",
                "basis_id": str(uuid4()),
            }
            assert not schema.is_valid({**body, "idea": change})
            if not effect:
                assert schema.schema["$defs"]["Idea"]["properties"]["kind"]["enum"] == ["ask_person", "look_deeper"]
            assert not schema.is_valid({**body, "evidence": ["unfrozen-row"]})
            assert not schema.is_valid({**body, "cause": "Safari lost 50 views."})
            assert not schema.is_valid({**body, "cause": "a" * 141})
            assert not schema.is_valid({**body, "not_proven": "a" * 121})
            assert not schema.is_valid({**body, "details": "a" * 601})
            assert not schema.is_valid({**body, "idea": {**body["idea"], "kind": "ask_person", "text": "a" * 141}})
            assert not schema.is_valid({**body, "idea": {**body["idea"], "expected_primary": 50}})
            started_at = timezone.now()
            scout_runs.return_value = [
                signals.ScoutRunForSkill(
                    skill_name=skill_name,
                    run_id=finished.scout_run_id,
                    task_run_id=UUID(finished.task_run_id),
                    started_at=started_at,
                    emitted_report_ids=(report_id,),
                )
            ]
            if idea_kind == "look_deeper":
                with patch(
                    "products.hogs.backend.service.get_task_run_completed_at",
                    return_value={UUID(finished.task_run_id): None},
                ):
                    assert self.client.get(url).json()["live"]["scouts"] == [finished.scout_run_id]
                    cursor = self.client.get(root + "changes/?compact=true").json()["cursor"]
                    page = self.client.get(root + f"changes/?cursor={cursor}").json()
                    assert not page["topics"]
                    assert page["live_scouts"] == {str(topic_id): [finished.scout_run_id]}
                assert "scouts" not in self.client.get(url).json()["live"]
            refused_records = [
                (body, now - timedelta(days=1)),
                ({**body, "evidence": ["unfrozen-row"]}, started_at),
                ({**body, "cause": "No other event carries this source."}, started_at),
                ({**body, "not_proven": "The frozen rows do not show why."}, started_at),
                *(
                    [({**body, "idea": {**body["idea"], "text": "Check the upload flow"}}, started_at)]
                    if effect
                    else []
                ),
            ]
            records = [(body, started_at)] if idea_kind == "ask_person" else [*refused_records, (body, started_at)]
            for payload, recorded_at in records:
                latest.return_value = signals.ScoutStructuredRecord(
                    payload=payload, recorded_at=recorded_at, skill_name=skill_name, run_id=finished.scout_run_id
                )
                with (
                    patch("products.hogs.backend.board.check_access"),
                    patch.object(
                        api, "create_and_run_task", side_effect=lambda **kw: task_create(**kw, start_workflow=False)
                    ),
                ):
                    if idea_kind == "ask_person":
                        topic.refresh_from_db(fields=["state"])
                        assert topic.state["goal_scout_runs"][trigger_id]["state"] == "running"
                        assert not self.client.get(url).json()["state"]["goal_findings"]
                        with (
                            patch.object(reconcile_topic_tasks, "delay", side_effect=reconcile_topic_tasks.run),
                            patch("products.hogs.backend.tasks.tasks.check_topic_goals.delay"),
                        ):
                            schedule_delegated_task_recovery()
                        assert trigger_id in self.client.get(url).json()["state"]["goal_findings"]
                    else:
                        goal_scouts.reconcile(topic)
                state = self.client.get(url).json()["state"]
                if payload is not body or recorded_at < now:
                    assert not state["goal_findings"]
            goal_scouts.reconcile(topic)
            state = self.client.get(url).json()["state"]
            assert list(state["goal_findings"]) == [trigger_id]
            assert state["goal_findings"][trigger_id]["report_id"] == report_id
            finding = state["goal_findings"][trigger_id]
            assert finding["evidence"][0]["before"] == 100
            assert finding["evidence"][0]["after"] == 50
            assert finding["evidence"][0]["gap"] == -50
            assert finding["finding"].startswith("On Safari, the recorded event count moved from 100 to 50.")
            if idea_kind != "ask_person":
                assert len(finding["evidence"]) == 1
                assert finding["finding"].count("moved from 100 to 50") == 1
                assert finding["evidence"][0]["what"] == "Safari (same values for macOS)"
            assert finding["cause"] == "" and "details" not in finding
            assert finding["not_proven"] == "This could mean fewer real actions or that the event was not sent."
            assert finding["idea"]["gap_label"] == ""
            question = next(row for row in state["threads"] if row["id"] == trigger_id)
            assert "Safari users shared fewer files" not in question["outcomes"][0]["Reply"]["text"]
            if idea_kind == "ask_person":
                assert not state["goal_proposals"] and not state["tasks"]
                assert question["need"]["kind"] == "goal_question"
                assert question["need"]["question"] == "Was the campaign stopped on purpose?"
                assert not question["need"].get("details")
                answer_message_id = str(uuid4())
                send(
                    {
                        "kind": "Chat",
                        "need_id": trigger_id,
                        "message_id": answer_message_id,
                        "task_id": str(uuid4()),
                        "text": "Yes, we paused it on purpose.",
                    }
                )
                state = self.client.get(url).json()["state"]
                finding = state["goal_findings"][trigger_id]
                assert finding["question_status"] == "answered"
                resolved = next(row["need"] for row in state["threads"] if row["id"] == trigger_id)
                assert resolved["resolution"]["message"] == (
                    "Saved your answer as a fact. I'll look again with your answer at the next check."
                )
                assert resolved["resolution"]["answer_message_id"] == answer_message_id
                assert any(
                    fact["id"] == finding["answer_fact_id"] and fact["text"] == "Yes, we paused it on purpose."
                    for fact in state["topic"]["facts"]
                )
                assert not state["tasks"]
                observation_message = str(uuid4())
                with patch("products.hogs.backend.chat.check_access"):
                    send(
                        {
                            "kind": "Chat",
                            "message_id": observation_message,
                            "task_id": str(uuid4()),
                            "text": "I took the campaign offline when our homepage changed.",
                        }
                    )
                turn = topic.turns.get(message_id=observation_message)
                paraphrase = "The owner paused the campaign after a homepage update."
                result = hogs_api.add_topic_context(
                    team=self.team,
                    user=self.user,
                    task_id=topic.conversation_id,
                    topic_id=topic_id,
                    kind="fact",
                    text=paraphrase,
                    effect="ask",
                    action="",
                    origin="owner_said",
                    fact_only=True,
                    source_url="https://example.com/unrelated",
                )
                complete_task_run(
                    team_id=self.team.pk,
                    run_id=turn.run_id,
                    output={"reply": "Should I propose a change?", "goal_status": {"status_only": True}},
                )
                finish_turn(turn.run_id, self.team.pk)
                state = self.client.get(url).json()["state"]
                fact = next(row for row in state["topic"]["facts"] if row["id"] == result["id"])
                assert fact["provenance"]["fact_origin"] == "owner_said"
                assert fact["provenance"]["source"] == {
                    "url": "",
                    "label": "Your message",
                    "message_id": observation_message,
                }
                answer_thread = next(row for row in state["threads"] if row["id"] == observation_message)
                assert answer_thread["outcomes"][-1]["Reply"]["text"] == "Saved. I'll use this at the next check."
                for round_number in (1, 2):
                    topic.refresh_from_db()
                    continuation = next(
                        row for row in topic.state["pending_goal_research"] if row.get("root_trigger_id") == trigger_id
                    )
                    assert continuation["round"] == round_number
                    assert continuation["followup"][0]["result"] == "Yes, we paused it on purpose."
                    goal_scouts.dispatch_pending(topic, continuation["id"])
                    assert "Yes, we paused it on purpose." in start.call_args.kwargs["run_note"]
                    assert "Yes, we paused it on purpose." in publish.call_args.kwargs["body"]
                    assert (
                        f'{{"from": "owner", "text": "{paraphrase}", "id": "{result["id"]}"}}'
                        in publish.call_args.kwargs["body"]
                    )
                    next_run_id = str(uuid4())
                    next_task_id = uuid4()
                    next_started = timezone.now()
                    execution.return_value = goal_scouts.Execution(
                        execution_id=str(uuid4()),
                        scout_run_id=next_run_id,
                        task_run_id=str(next_task_id),
                        status="completed",
                    )
                    scout_runs.return_value = [
                        signals.ScoutRunForSkill(
                            skill_name=skill_name,
                            run_id=next_run_id,
                            task_run_id=next_task_id,
                            started_at=next_started,
                            emitted_report_ids=(),
                        )
                    ]
                    next_record = {
                        **body,
                        "trigger_id": continuation["id"],
                        "evidence": [segment],
                        "idea": {**body["idea"], "text": "Was the campaign moved to another channel?"},
                    }
                    if round_number == 2:
                        schema = Draft202012Validator(publish.call_args.kwargs["structured_output_schema"])
                        assert not schema.is_valid(next_record)
                        next_record["idea"] = None
                    latest.return_value = signals.ScoutStructuredRecord(
                        payload=next_record, recorded_at=next_started, skill_name=skill_name, run_id=next_run_id
                    )
                    goal_scouts.reconcile(topic)
                    if round_number == 1:
                        state = self.client.get(url).json()["state"]
                        assert state["goal_findings"][continuation["id"]]["finding"] == ""
                        assert not state["goal_findings"][continuation["id"]]["evidence"]
                        event = next(row for row in state["threads"] if row["id"] == continuation["id"])
                        assert event["outcomes"][0]["Reply"]["text"] == "Was the campaign moved to another channel?"
                        send(
                            {
                                "kind": "Chat",
                                "need_id": continuation["id"],
                                "message_id": str(uuid4()),
                                "task_id": str(uuid4()),
                                "text": "The campaign did not move to a new channel.",
                            }
                        )
                topic.refresh_from_db()
                assert not any(row.get("root_trigger_id") == trigger_id for row in topic.state["pending_goal_research"])
                assert (
                    "without a supported product change"
                    in topic.state["goal_findings"][continuation["id"]]["route_reason"]
                )
                return
            if idea_kind == "look_deeper":
                assert not state["goal_proposals"]
                assert not state["tasks"]
                assert finding["check_status"] == "held"
                assert question["need"]["question"] == "Start this check?"
                assert [(row["id"], row["label"]) for row in question["need"]["options"]] == [
                    ("approve", "Start check"),
                    ("decline", "Not now"),
                ]
                approve = {"kind": "ResolveNeed", "need_id": trigger_id, "option": "approve"}
                check_rule_id = uuid4()
                send(
                    {
                        "kind": "AddRule",
                        "rule": {
                            "id": str(check_rule_id),
                            "text": "Block follow-up",
                            "effect": {"Deny": "start-follow-up"},
                            "created_at": now.isoformat(),
                        },
                    }
                )
                send(approve, expected="rejected")
                send({"kind": "RemoveRule", "rule": str(check_rule_id)})
                send({"kind": "SetBudget", "weekly_usd": 1})
                with patch(
                    "products.hogs.backend.budget.week_spend",
                    return_value=SimpleNamespace(spent_usd=1, scout_cost_known=True),
                ):
                    send(approve)
                state = self.client.get(url).json()["state"]
                assert not state["tasks"]
                assert next(row for row in state["threads"] if row["id"] == trigger_id)["need"]["status"] == "open"
                send({"kind": "SetBudget", "weekly_usd": None})
                with (
                    patch("products.hogs.backend.board.check_access"),
                    patch.object(
                        api, "create_and_run_task", side_effect=lambda **kw: task_create(**kw, start_workflow=False)
                    ),
                ):
                    send(approve)
                state = self.client.get(url).json()["state"]
                finding = state["goal_findings"][trigger_id]
                assert finding["check_status"] == "started" and not state["topic"]["rules"]
                need = next(row["need"] for row in state["threads"] if row["id"] == trigger_id)
                assert need["resolution"] == {
                    "option": "approve",
                    "message": "Started the check.",
                    "task_id": finding["research_task_id"],
                    "task_column": "InProgress",
                }
                job = BoardRun.objects.for_team(self.team.pk).get(
                    topic_id=topic_id, item_id=finding["research_task_id"]
                )
                item = next(row for row in state["tasks"] if row["id"] == finding["research_task_id"])
                assert "PostHog check" in item["instructions"]
                assert '"country": "country"' in item["instructions"]
                assert brief_series(item["instructions"])[0]["properties"] == [event_filter]
                complete_task_run(
                    team_id=self.team.pk,
                    run_id=job.run_id,
                    output={"result_type": "needs_information", "information_needed": "the page your replay reached"},
                )
                finish_board(job.run_id, self.team.pk)
                state = self.client.get(url).json()["state"]
                card = next(row["need"] for row in state["threads"] if row.get("need", {}).get("kind") == "question")
                assert card["question"] == "What can you tell me about the page your replay reached?"
                status_message = str(uuid4())
                with patch("products.hogs.backend.chat.check_access"):
                    send({"kind": "Chat", "message_id": status_message, "task_id": str(uuid4()), "text": "Any news?"})
                chat_run = topic.turns.get(message_id=status_message).run_id
                chat_prompt = self.run_details(chat_run).state["pending_user_message"]
                assert brief_series(chat_prompt) == brief_series(item["instructions"])
                label = "Server comparison totals and segments: "
                comparison = loads(
                    next(line.removeprefix(label) for line in chat_prompt.splitlines() if line.startswith(label))
                )
                assert comparison["before"]["value"] == 100 and comparison["after"]["value"] == 50
                assert {
                    "property": "browser",
                    "value": "Safari",
                    "unit": "value",
                    "before": 100,
                    "after": 50,
                } in comparison["segments"]
                assert "Comparison windows in UTC (start inclusive, end exclusive)" in chat_prompt
                complete_task_run(
                    team_id=self.team.pk, run_id=chat_run, output={"reply": "", "goal_status": {"status_only": True}}
                )
                finish_turn(chat_run, self.team.pk)
                status_reply = self._chat_reply(url, chat_run)
                assert status_reply.endswith("One question is waiting for you above.")
                assert card["question"] not in status_reply
                person_message = str(uuid4())
                replay = "The replay reached the detail page after an upload."
                with patch("products.hogs.backend.board.check_access"):
                    send(
                        {
                            "kind": "Chat",
                            "need_id": card["id"],
                            "message_id": person_message,
                            "task_id": str(uuid4()),
                            "text": replay,
                        }
                    )
                job = topic.board_runs.filter(item_id=finding["research_task_id"]).latest("id")
                state = self.client.get(url).json()["state"]
                assert all(row["text"] != replay for row in state["topic"]["facts"])
                resolved = next(row["need"] for row in state["threads"] if row["id"] == card["id"])
                assert resolved["resolution"]["message"] == "Passed your answer to the task."
                assert replay in self.run_details(job.run_id).state["pending_user_message"]
                complete_task_run(
                    team_id=self.team.pk,
                    run_id=job.run_id,
                    output={
                        "result_type": "conclusion",
                        "conclusion": "Safari uploads fell by 42. The drop coincides with a browser release.",
                        "details": "I compared the prior and latest periods.\n\n- Before: 50\n- After: 8",
                        "answered": research_answer,
                        "basis": "both",
                        "needs_input": True,
                        "question": "Should I open a pull request?",
                    },
                )
                finish_board(job.run_id, self.team.pk)
                state = self.client.get(url).json()["state"]
                assert len(state["goal_findings"]) == 2
                [finished_check] = [row for row in state["goal_findings"].values() if row.get("research_result")]
                result = finished_check["research_result"]
                assert result["details"].endswith("- After: 8")
                assert result["basis"] == "both" and result["conclusion"].startswith("From what you told me:")
                assert not any(row.get("need", {}).get("status") == "open" for row in state["threads"])
                assert any(row.get("root_trigger_id") == trigger_id for row in state["pending_goal_research"])
                context = reply_context(state)
                assert '"question": "Start this check?", "status": "resolved"' in context
                assert '"task_status": "Done"' in context
                assert any(
                    reply.get("Reply", {}).get("text") == "I'll look again with this result at the next check."
                    for thread in state["threads"]
                    for reply in thread["outcomes"]
                )
                continued = next(
                    row for row in state["pending_goal_research"] if row.get("root_trigger_id") == trigger_id
                )
                if research_answer == "partly":
                    message_id = str(uuid4())
                    with patch("products.hogs.backend.chat.check_access"):
                        send(
                            {"kind": "Chat", "message_id": message_id, "task_id": str(uuid4()), "text": "Yes, fix it."}
                        )
                    turn = topic.turns.get(message_id=message_id)
                    task = api.get_task_detail(turn.topic.conversation_id, self.team.pk, self.user.pk)
                    assert task and task.json_schema
                    assert task.repositories == [] and task.github_integration is None
                    reply = {
                        "reply": "I made the change and opened a pull request.",
                        "product_change": {
                            "text": "Restore uploads on Safari",
                            "effect": "fixes_tracking",
                            "basis_id": finished_check["trigger_id"],
                        },
                    }
                    Draft202012Validator(task.json_schema).validate(reply)
                    assert not Draft202012Validator(task.json_schema).is_valid(
                        {**reply, "product_change": {**reply["product_change"], "basis_id": str(uuid4())}}
                    )
                    complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output=reply)
                    with self.captureOnCommitCallbacks(execute=True):
                        run_saved(
                            None,
                            SimpleNamespace(
                                id=turn.run_id, team_id=self.team.pk, origin_product="hogs", state={}, is_terminal=True
                            ),
                            created=False,
                        )
                    assert (
                        self._chat_reply(url, turn.run_id)
                        == "Choose a repository on the proposal to review the change."
                    )
                    topic.refresh_from_db()
                    [proposal] = topic.state["goal_proposals"].values()
                    assert proposal["gap_label"].endswith("Based on the finished check.")
                    assert (
                        result["conclusion"]
                        in loads(proposal["brief"].split("\n\n", 1)[1])["supporting_evidence"]["text"]
                    )
                    assert not topic.board_runs.filter(item_id=proposal["id"]).exists()
                    card = next(row["need"] for row in topic.state["threads"] if row["id"] == continued["id"])
                    assert card["question"] == "Link a repository"
                    with (
                        patch("products.hogs.backend.board.check_access"),
                        patch("products.hogs.backend.replication.personal_repository_available", return_value=True),
                        patch.object(api, "personal_repository_available", return_value=True),
                        patch.object(
                            api,
                            "create_and_run_task",
                            side_effect=lambda **kw: task_create(**{**kw, "repositories": None}, start_workflow=False),
                        ) as create_build,
                    ):
                        send(
                            {
                                "kind": "ResolveNeed",
                                "need_id": card["id"],
                                "option": "link_repo",
                                "text": "example/demo",
                            }
                        )
                        topic.refresh_from_db()
                        card = next(row["need"] for row in topic.state["threads"] if row["id"] == continued["id"])
                        assert card["options"][0]["person_only"]
                        send({"kind": "ResolveNeed", "need_id": card["id"], "option": "approve"})
                    assert create_build.call_args.kwargs["profile"].key == "hogs.build"
                    assert create_build.call_args.kwargs["options"].github_access == "write"
                    assert topic.board_runs.filter(item_id=proposal["id"]).exists()
                    return
                goal_scouts.dispatch_pending(topic, continued["id"])
                schema = publish.call_args.kwargs["structured_output_schema"]
                if research_answer == "no":
                    assert schema["$defs"]["Idea"]["properties"]["kind"]["enum"] == ["ask_person"]
                    return
                assert "change_product" in schema["$defs"]["Idea"]["properties"]["kind"]["enum"]
                started = timezone.now()
                run = signals.ScoutRunForSkill(
                    skill_name=skill_name,
                    run_id=str(uuid4()),
                    task_run_id=uuid4(),
                    started_at=started,
                    emitted_report_ids=(),
                )
                scout_runs.return_value = [run]
                execution.return_value = goal_scouts.Execution(
                    execution_id=str(uuid4()),
                    scout_run_id=run.run_id,
                    task_run_id=str(run.task_run_id),
                    status="completed",
                )
                followup = {
                    **body,
                    "trigger_id": continued["id"],
                    "idea": {**change, "text": "Restore uploads on Safari", "basis_id": finished_check["trigger_id"]},
                }
                assert Draft202012Validator(schema).is_valid(followup)
                latest.return_value = signals.ScoutStructuredRecord(
                    payload=followup, recorded_at=started, skill_name=skill_name, run_id=run.run_id
                )
                goal_scouts.reconcile(topic)
                topic.refresh_from_db()
                [proposal] = topic.state["goal_proposals"].values()
                assert proposal["gap_label"].endswith("Based on the finished check.")
                assert (
                    result["conclusion"] in loads(proposal["brief"].split("\n\n", 1)[1])["supporting_evidence"]["text"]
                )
                return

            proposal_id, proposal = next(iter(state["goal_proposals"].items()))
            assert proposal["status"] == "open" and state["tasks"] == []
            assert question["key"] == f"chat-event:{trigger_id}"
            assert question["need"]["kind"] == "proposal"
            assert {row["id"]: row["input"] for row in question["need"]["options"]} == {
                "link_repo": "repository",
                "decline": None,
            }
            assert [row["emphasis"] for row in question["need"]["options"]] == ["primary", "default"]
            reply = question["outcomes"][0]["Reply"]
            assert reply["text"].endswith(proposal["step"])
            orphan_id = str(uuid4())
            orphan = {
                **question,
                "id": orphan_id,
                "key": f"chat-event:{orphan_id}",
                "need": {**question["need"], "id": orphan_id, "source": str(uuid4())},
            }
            topic.refresh_from_db()
            topic.state["threads"].append(orphan)
            Topic.objects.for_team(self.team.pk).filter(pk=topic_id).update(state=topic.state)
            snapshot = self.client.get(url).json()
            closed = next(row for row in snapshot["state"]["threads"] if row["id"] == orphan_id)
            assert closed["need"]["status"] == "closed"
            assert closed["summary"] == closed["outcomes"][0]["Reply"]["text"] == reply["text"]
            assert proposal["effect"] == effect
            assert (
                proposal["gap_label"]
                == (
                    "Should restore missing events for Page views."
                    if effect == "fixes_tracking"
                    else "Adds data for the next check. The measure will not move."
                )
                + " Based on what you told me."
            )
            with (
                patch("products.hogs.backend.board.check_access"),
                patch("products.hogs.backend.replication.personal_repository_available", return_value=True),
                patch.object(api, "personal_repository_available", return_value=True),
                patch.object(
                    api,
                    "create_and_run_task",
                    side_effect=lambda **kw: task_create(**{**kw, "repositories": None}, start_workflow=False),
                ) as create_task,
            ):
                send({"kind": "ResolveNeed", "need_id": trigger_id, "option": "link_repo", "text": "example/demo"})
                state = self.client.get(url).json()["state"]
                question = next(row for row in state["threads"] if row["id"] == trigger_id)
                assert {row["id"] for row in question["need"]["options"]} == {"approve", "decline"}
                status_message = str(uuid4())
                fact_message = str(uuid4())
                with patch("products.hogs.backend.chat.check_access"):
                    send(
                        {"kind": "Chat", "message_id": status_message, "task_id": str(uuid4()), "text": "Any updates?"}
                    )
                chat_run = topic.turns.get(message_id=status_message).run_id
                complete_task_run(
                    team_id=self.team.pk, run_id=chat_run, output={"reply": "", "goal_status": {"status_only": True}}
                )
                finish_turn(chat_run, self.team.pk)
                status_reply = self._chat_reply(url, chat_run)
                assert status_reply.endswith("One question is waiting for you above.")
                assert "Should I start this task?" not in status_reply
                with patch("products.hogs.backend.chat.check_access"):
                    send(
                        {
                            "kind": "Chat",
                            "message_id": fact_message,
                            "task_id": str(uuid4()),
                            "text": "The preview is our reference for the share event.",
                        }
                    )
                hogs_api.add_topic_context(
                    team=self.team,
                    user=self.user,
                    task_id=topic.conversation_id,
                    topic_id=topic_id,
                    kind="fact",
                    text="The preview is our reference for the share event.",
                    effect="ask",
                    action="",
                    origin="owner_said",
                    fact_only=True,
                )
                topic.refresh_from_db()
                assert not any(
                    row["status"] in {"pending", "submitted"} for row in topic.state["pending_goal_research"]
                )
                chat_run = topic.turns.get(message_id=fact_message).run_id
                complete_task_run(
                    team_id=self.team.pk, run_id=chat_run, output={"reply": "", "goal_status": {"status_only": True}}
                )
                finish_turn(chat_run, self.team.pk)
                assert self._chat_reply(url, chat_run) == "Saved. I'll use this at the next check."
                send({"kind": "ResolveNeed", "need_id": trigger_id, "option": "approve"})
                assert create_task.call_args.kwargs["repositories"] == ["example/demo"]
                assert create_task.call_args.kwargs["create_pr"] is True
                assert create_task.call_args.kwargs["profile"].create_pr is True
                assert create_task.call_args.kwargs["profile"].restrict_github_workflow_changes is True
                assert create_task.call_args.kwargs["profile"].network.levels == ("full",)
                task_description = create_task.call_args.kwargs["description"]
                assert (
                    saved_fact in task_description
                    and "Never return a pull request this run did not create." in task_description
                )
                assert "Change only the files needed for the approved product step." in task_description
                assert '"country": "country"' in task_description and '"$pageview"' in task_description
                assert brief_series(task_description)[0]["properties"] == [event_filter]
                assert '"before": 100' in task_description and '"after": 50' in task_description
                assert "hogs_scout:write" not in create_task.call_args.kwargs["options"].mcp_scopes
            job = BoardRun.objects.for_team(self.team.pk).get(topic_id=topic_id)
            complete_task_run(
                team_id=self.team.pk,
                run_id=job.run_id,
                output={
                    "outcome": "blocked",
                    "reason": "GitHub refused the signed commit.",
                    "question": "Can you grant the integration write access?",
                },
            )
            finish_board(job.run_id, self.team.pk)
            state = self.client.get(url).json()["state"]
            attempt = state["goal_proposals"][proposal_id]
            assert (attempt["status"], attempt["build_result"]["outcome"], attempt["outcome_fact_id"]) == (
                "approved",
                "blocked",
                None,
            )
            retry = {"kind": "ResolveNeed", "need_id": attempt["result_thread"], "option": "retry"}
            assert not any(row.get("need", {}).get("kind") == "question" for row in state["threads"])
            assert (
                next(row["need"] for row in state["threads"] if row["id"] == retry["need_id"])["kind"] == "change_retry"
            )
            with (
                patch("products.hogs.backend.board.check_access"),
                patch.object(api, "personal_repository_available", return_value=True),
            ):
                send(retry)
            job = BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic_id).latest("id")
            complete_task_run(
                team_id=self.team.pk,
                run_id=job.run_id,
                output={
                    "outcome": "change_ready",
                    "pr_url": "https://github.com/example/demo/pull/42",
                    "pr_merged": True,
                },
            )
            with patch.object(api, "is_verified_task_pr_url", return_value=False):
                finish_board(job.run_id, self.team.pk)
            waiting = self.client.get(url).json()["state"]["goal_proposals"][proposal_id]
            assert (waiting["status"], waiting["build_result"]["outcome"], waiting["outcome_fact_id"]) == (
                "approved",
                "incomplete",
                None,
            )
            with patch.object(api, "is_verified_task_pr_url", return_value=True):
                finish_board(job.run_id, self.team.pk)
            state = self.client.get(url).json()["state"]
            ready = state["goal_proposals"][proposal_id]
            assert "Based on what you told me." in ready["gap_label"]
            original_need = next(row["need"] for row in state["threads"] if row["id"] == ready["trigger_id"])
            assert original_need["status"] == "resolved" and original_need["resolution"]["option"] == "approve"
            assert (ready["status"], ready["build_result"]["pull_request_state"], ready["outcome_fact_id"]) == (
                "ready",
                "merged",
                None,
            )
            with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
                check_goals(self.team.pk, self.user.pk, topic_id, now=now + timedelta(days=2))
            state = self.client.get(url).json()["state"]
            assert not any(row["mode"] == "measure" for row in state["pending_goal_research"])
            result_thread = next(row for row in state["threads"] if row["id"] == ready["result_thread"])
            assert result_thread["outcomes"][0]["Reply"]["text"] == (
                "The change is ready for review. [Open pull request](https://github.com/example/demo/pull/42)."
            )
            status_card = result_thread["need"]
            assert status_card["question"] == (
                "Is the new data available?" if effect == "adds_data" else "Is this change live?"
            )
            send({"kind": "ResolveNeed", "need_id": status_card["id"], "option": "wait"})
            send({"kind": "ResolveNeed", "need_id": status_card["id"], "option": "live"})
            state = self.client.get(url).json()["state"]
            completed = state["goal_proposals"][proposal_id]
            fact = next(row for row in state["topic"]["facts"] if row["id"] == completed["outcome_fact_id"])
            assert (completed["status"], completed["live_at"]) == ("completed", fact["provenance"]["at"])
            assert completed["build_result"]["pr_url"] == "https://github.com/example/demo/pull/42"
            if effect != "adds_data":
                assert any(
                    row["summary"] == "I'll measure the result at the next daily check." for row in state["threads"]
                )
            with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
                check_goals(self.team.pk, self.user.pk, topic_id, now=now + timedelta(days=3))
            state = self.client.get(url).json()["state"]
            if effect == "adds_data":
                assert not any(row["mode"] == "measure" for row in state["pending_goal_research"])
                assert any(
                    thread["summary"] == "I’ll use the new data at the next check." for thread in state["threads"]
                )
                return
            measure = next(row for row in state["pending_goal_research"] if row["mode"] == "measure")
            start.side_effect = TimeoutError("no response")
            goal_scouts.dispatch_pending(topic, measure["id"])
            goal_scouts.dispatch_pending(topic, measure["id"])
            recovered = signals.ScoutRunForSkill(
                skill_name=skill_name,
                run_id=str(uuid4()),
                task_run_id=uuid4(),
                started_at=timezone.now(),
                emitted_report_ids=(),
            )
            scout_runs.return_value = [recovered]
            with patch.object(
                goal_scouts,
                "get_task_run",
                return_value=SimpleNamespace(is_terminal=True, status="failed", completed_at=timezone.now()),
            ):
                goal_scouts.reconcile(topic)
            topic.refresh_from_db()
            assert topic.state["goal_scout_runs"][measure["id"]]["task_run_id"] == str(recovered.task_run_id)
            state = self.client.get(url).json()["state"]
            retrying = next(row for row in state["pending_goal_research"] if row["id"] == measure["id"])
            assert (retrying["status"], retrying["attempts"]) == ("pending", 1)
            goal_scouts.dispatch_pending(topic, measure["id"])
            assert start.call_count == 2
            start.side_effect = None
            task_run.return_value = SimpleNamespace(is_terminal=True, status="failed", completed_at=None)
            for attempt in (2, 3):
                later = datetime.fromisoformat(retrying["retry_at"]) + timedelta(minutes=1)
                failed_scout = signals.ScoutRunForSkill(
                    skill_name=skill_name,
                    run_id=str(uuid4()),
                    task_run_id=uuid4(),
                    started_at=later + timedelta(seconds=1),
                    emitted_report_ids=(),
                )
                scout_runs.return_value = [failed_scout]
                execution.return_value = goal_scouts.Execution(
                    execution_id=str(uuid4()),
                    scout_run_id=failed_scout.run_id,
                    task_run_id=str(failed_scout.task_run_id),
                    status="completed",
                    closed_at=later + timedelta(seconds=2),
                )
                with (
                    patch.object(timezone, "now", return_value=later),
                    patch.dict(environ, {"HOGS_GOAL_SCOUT_DISPATCH": "true"}),
                ):
                    goal_scouts.advance_research(topic)
                with patch.object(timezone, "now", return_value=later + timedelta(minutes=1)):
                    goal_scouts.advance_research(topic)
                topic.refresh_from_db()
                assert topic.state["goal_scout_runs"][measure["id"]]["outcome"] == "failed"
                state = self.client.get(url).json()["state"]
                retrying = next(row for row in state["pending_goal_research"] if row["id"] == measure["id"])
                assert retrying["attempts"] == attempt
                assert retrying["status"] == ("pending" if attempt == 2 else "failed")
            assert retrying["status"] == "failed"
            assert retrying["reason"] == "The goal Scout failed three times."
            goal_scouts.dispatch_pending(topic, measure["id"])
            assert start.call_count == 4

            new_id = str(uuid4())
            goal = next(row for row in state["topic"]["goals"] if row["id"] == str(primary))
            current_value = trigger["comparison"]["after"]["value"]
            empty_trigger = {
                **trigger,
                "id": new_id,
                "goal_revision": goal["revision"],
                "status": "pending",
                "mode": "opportunity",
                "comparison": {
                    "before": {**trigger["comparison"]["before"], "value": current_value},
                    "after": trigger["comparison"]["after"],
                },
                "segments": [],
            }
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "StoreGoalChecks",
                    "measurements": [
                        {"goal": str(primary), "update": {}, "replace_trigger": False, "trigger": empty_trigger}
                    ],
                },
            )
            goal_scouts.dispatch_pending(topic, new_id)
            started_at = timezone.now()
            empty_run = signals.ScoutRunForSkill(
                skill_name=skill_name,
                run_id=str(uuid4()),
                task_run_id=uuid4(),
                started_at=started_at,
                emitted_report_ids=(),
            )
            scout_runs.return_value = [empty_run]
            latest.return_value = signals.ScoutStructuredRecord(
                payload={
                    "trigger_id": new_id,
                    "cause": "Based on the data, views stayed flat. No segment accounted for a change.",
                    "not_proven": "The data shows no meaningful change, so no cause is tested.",
                    "evidence": [],
                    "idea": None,
                },
                recorded_at=started_at,
                skill_name=skill_name,
                run_id=empty_run.run_id,
            )
            task_run.return_value = SimpleNamespace(is_terminal=True, status="completed", completed_at=started_at)
            execution.return_value = goal_scouts.Execution(
                execution_id=str(uuid4()),
                scout_run_id=empty_run.run_id,
                task_run_id=str(empty_run.task_run_id),
                status="completed",
                closed_at=started_at,
            )
            goal_scouts.reconcile(topic)
            with patch.object(timezone, "now", return_value=started_at + timedelta(minutes=11)):
                goal_scouts.reconcile(topic)
            state = self.client.get(url).json()["state"]
            no_finding = next(row for row in state["pending_goal_research"] if row["id"] == new_id)
            assert (no_finding["status"], no_finding["attempts"]) == ("no_finding", 1)
            assert all(thread["id"] != new_id for thread in state["threads"])
            topic.refresh_from_db()
            assert topic.state["goal_scout_runs"][new_id]["state"] == "accepted"
            goal_scouts.dispatch_pending(topic, new_id)
            assert start.call_count == 5

            refused_id = str(uuid4())
            refused_trigger = {**trigger, "id": refused_id, "goal_revision": goal["revision"], "status": "pending"}
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "StoreGoalChecks",
                    "measurements": [
                        {"goal": str(primary), "update": {}, "replace_trigger": False, "trigger": refused_trigger}
                    ],
                },
            )
            later = started_at + timedelta(minutes=12)
            change_verb_reason = "The idea.text field must start with a change verb, such as Add, Fix, or Restore."
            for attempt in (1, 2, 3):
                with patch.object(timezone, "now", return_value=later):
                    goal_scouts.dispatch_pending(topic, refused_id)
                if attempt == 2:
                    dossier = publish.call_args.kwargs["body"]
                    line = f"Correct the previous record refusal: {change_verb_reason}"
                    assert line in dossier.splitlines()
                started = later + timedelta(seconds=1)
                rejected = signals.ScoutRunForSkill(
                    skill_name=skill_name,
                    run_id=str(uuid4()),
                    task_run_id=uuid4(),
                    started_at=started,
                    emitted_report_ids=(),
                )
                scout_runs.return_value = [rejected]
                refused_payload = {**body, "trigger_id": refused_id, "cause": "a" * 141}
                log = ""
                expected_reason = "The cause field must be at most 140 characters."
                if attempt == 1:
                    refused_payload = {
                        **body,
                        "trigger_id": refused_id,
                        "idea": {**body["idea"], "text": "Check the Safari share button."},
                    }
                    expected_reason = change_verb_reason
                    assert Draft202012Validator(publish.call_args.kwargs["structured_output_schema"]).is_valid(
                        refused_payload
                    )
                latest.return_value = signals.ScoutStructuredRecord(
                    payload=refused_payload,
                    recorded_at=started,
                    skill_name=skill_name,
                    run_id=rejected.run_id,
                )
                if attempt == 2:
                    payload_with_digits = {
                        **body,
                        "trigger_id": refused_id,
                        "idea": {**body["idea"], "text": "Check Safari 17."},
                    }
                    command = "call scout-record-output " + dumps(
                        {"run_id": rejected.run_id, "records": [{"payload": payload_with_digits}]}
                    )
                    log = dumps({"notification": {"params": {"update": {"rawInput": {"command": command}}}}})
                    latest.return_value = None
                    expected_reason = "The idea.text field must not contain digits."
                task_run.return_value = SimpleNamespace(
                    is_terminal=True, status="completed", completed_at=started, task_id=uuid4()
                )
                execution.return_value = goal_scouts.Execution(
                    execution_id=str(uuid4()),
                    scout_run_id=rejected.run_id,
                    task_run_id=str(rejected.task_run_id),
                    status="completed",
                    closed_at=started,
                )
                with (
                    patch.object(timezone, "now", return_value=started + timedelta(minutes=11)),
                    patch.object(goal_scouts, "read_task_run_log_tail", return_value=log),
                    patch.dict(environ, {"HOGS_GOAL_SCOUT_DISPATCH": "true"}),
                    patch.object(goal_scouts.check_topic_goals, "apply_async") as retry,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    goal_scouts.reconcile(topic)
                state = self.client.get(url).json()["state"]
                refused = next(row for row in state["pending_goal_research"] if row["id"] == refused_id)
                assert (refused["status"], refused["attempts"]) == ("record_refused", attempt)
                topic.refresh_from_db(fields=["state"])
                assert topic.state["goal_scout_runs"][refused_id]["record_refusal"] == expected_reason
                assert refused_id not in state["goal_findings"]
                if attempt < 3:
                    assert refused["reason"] == "The check ended without a usable result. I’ll try again."
                    later = datetime.fromisoformat(refused["retry_at"])
                    assert later == started + timedelta(minutes=30)
                    retry.assert_called_once_with(args=(self.team.pk, self.user.pk, str(topic_id)), countdown=19 * 60)
                    with patch.object(timezone, "now", return_value=later - timedelta(seconds=1)):
                        goal_scouts.dispatch_pending(topic, refused_id)
                    assert start.call_count == 5 + attempt
                else:
                    retry.assert_not_called()
                    assert refused["reason"] == "The check ended without a usable result." and "retry_at" not in refused

            measured_id = str(uuid4())
            recovery = {
                **measure,
                "id": measured_id,
                "comparison": {"before": trigger["comparison"]["after"], "after": trigger["comparison"]["before"]},
                "segments": [],
            }
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "StoreGoalChecks",
                    "measurements": [
                        {"goal": str(primary), "update": {}, "replace_trigger": False, "trigger": recovery}
                    ],
                },
            )
            goal_scouts.dispatch_pending(topic, measured_id)
            started = timezone.now()
            measured_run = signals.ScoutRunForSkill(
                skill_name=skill_name,
                run_id=str(uuid4()),
                task_run_id=uuid4(),
                started_at=started,
                emitted_report_ids=(),
            )
            scout_runs.return_value = [measured_run]
            task_run.return_value = SimpleNamespace(is_terminal=True, status="completed", completed_at=started)
            execution.return_value = goal_scouts.Execution(
                execution_id=str(uuid4()),
                scout_run_id=measured_run.run_id,
                task_run_id=str(measured_run.task_run_id),
                status="completed",
                closed_at=started,
            )
            latest.return_value = signals.ScoutStructuredRecord(
                payload={**body, "trigger_id": measured_id, "evidence": [], "idea": None},
                recorded_at=started,
                skill_name=skill_name,
                run_id=measured_run.run_id,
            )
            with patch.object(timezone, "now", return_value=now + timedelta(days=4)):
                goal_scouts.reconcile(topic)
            state = self.client.get(url).json()["state"]
            measured = state["goal_findings"][measured_id]
            assert measured["finding"] == "Overall it moved from 50 to 100. That is back to the level before the drop."
            assert not measured["cause"] and "details" not in measured
            context_url = f"/api/projects/{self.team.pk}/hogs/topics/{topic_id}/"
            [status] = [
                row
                for row in self.client.get(context_url).json()["context"]["goal_status"]
                if row["goal"] == "Improve activation"
            ]
            assert status["current"] == "measurement" and status["last_check"]["value"] == 50
            assert status["last_measurement"]["supersedes_finding"] == trigger_id
            assert status["proposals"][0]["status"] == "live"
            message_id = str(uuid4())
            with patch("products.hogs.backend.chat.check_access"):
                send(
                    {"kind": "Chat", "message_id": message_id, "task_id": str(uuid4()), "text": "How is my goal doing?"}
                )
            run = topic.turns.get(message_id=message_id).run_id
            assert '"current": "measurement"' in self.run_details(run).state["pending_user_message"]
            complete_task_run(
                team_id=self.team.pk,
                run_id=run,
                output={"reply": "The number is still down.", "goal_status": {}},
            )
            finish_turn(run, self.team.pk)
            state = self.client.get(url).json()["state"]
            reply = next(row for row in state["threads"] if row["id"] == message_id)["outcomes"][-1]["Reply"]["text"]
            assert "Overall it moved from 50 to 100. That is back to the level before the drop." in reply
            assert "https://github.com/example/demo/pull/42" in reply
            assert reply.endswith("2 questions are waiting for you above.")
            assert "The number is still down." not in reply
            message_id = str(uuid4())
            with patch("products.hogs.backend.chat.check_access"):
                send(
                    {
                        "kind": "Chat",
                        "message_id": message_id,
                        "task_id": str(uuid4()),
                        "text": "How is my goal doing, and what does the insight count?",
                    }
                )
            run = topic.turns.get(message_id=message_id).run_id
            complete_task_run(
                team_id=self.team.pk,
                run_id=run,
                output={"reply": "The insight counts signups.", "goal_status": {"status_only": False}},
            )
            finish_turn(run, self.team.pk)
            state = self.client.get(url).json()["state"]
            mixed_reply = next(row for row in state["threads"] if row["id"] == message_id)["outcomes"][-1]["Reply"][
                "text"
            ]
            assert mixed_reply == f"{reply}\n\nThe insight counts signups."
            with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
                check_goals(self.team.pk, self.user.pk, topic_id, now=now + timedelta(days=5))
            refreshed = self.client.get(context_url).json()["context"]["goal_status"][0]
            assert refreshed["current"] == "check"
            assert refreshed["last_measurement"] == status["last_measurement"]

            stop_id = str(uuid4())
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "StoreGoalChecks",
                    "measurements": [
                        {
                            "goal": str(primary),
                            "update": {},
                            "replace_trigger": False,
                            "trigger": {**empty_trigger, "id": stop_id},
                        }
                    ],
                },
            )
            goal_scouts.dispatch_pending(topic, stop_id)
            send({"kind": "StopWork"})
            state = self.client.get(url).json()["state"]
            assert next(row for row in state["pending_goal_research"] if row["id"] == stop_id)["status"] == "stopped"
            assert any(row["summary"] == "Stopped the goal research." and not row["unseen"] for row in state["threads"])

    def test_cannot_bind_an_unknown_task(self) -> None:
        topic = Topic.objects.for_team(self.team.id).create(
            team=self.team, owner=self.user, title="Retention", mission="Look for churn"
        )
        url = f"/api/projects/{self.team.id}/hogs/topics/{topic.pk}/conversation/"
        assert self.client.post(url, {"task_id": str(uuid4())}).status_code == 400
        topic.refresh_from_db()
        assert topic.conversation_id is None

    def test_cannot_read_another_members_topic(self) -> None:
        other = self._create_user("other@example.com")
        topic = Topic.objects.for_team(self.team.id).create(
            team=self.team, owner=other, title="Private", mission="Member research"
        )
        url = f"/api/projects/{self.team.id}/hogs/topics/"
        assert self.client.get(url).json()["results"] == []
        assert self.client.get(f"{url}{topic.pk}/").status_code == 404

    def test_replica_retries_and_pulls_board_edits(self) -> None:
        url = f"/api/projects/{self.team.pk}/hogs/v1/"
        topic, task = str(uuid4()), str(uuid4())
        batch = {
            "commands": [
                {
                    "id": str(uuid4()),
                    "topic": topic,
                    "command": {"kind": "CreateTopicWithoutSort", "name": "Activation", "mission": "Explain dropoff"},
                },
                {
                    "id": str(uuid4()),
                    "topic": topic,
                    "command": {"kind": "AddConfiguredTask", "id": task, "title": "Review onboarding", "start": False},
                },
                {"id": str(uuid4()), "topic": topic, "command": {"kind": "RemoveFact", "fact": str(uuid4())}},
                {
                    "id": str(uuid4()),
                    "topic": topic,
                    "command": {
                        "kind": "AddRule",
                        "rule": {
                            "id": str(uuid4()),
                            "text": "Block merges",
                            "effect": {"Deny": "merge-pr"},
                            "created_at": "2026-12-01T10:00:00Z",
                        },
                    },
                },
            ]
        }
        first = self.client.post(url + "commands/", batch, format="json")
        assert first.status_code == 200, first.content
        assert [r["status"] for r in first.json()["results"]] == ["applied", "applied", "rejected", "rejected"]
        assert first.json()["results"][2]["reason"] == "This fact no longer exists. Reload and try again."
        assert first.json()["results"][3]["reason"] == "Choose an action that Hogs can enforce."
        assert self.client.post(url + "commands/", batch, format="json").json() == first.json()
        page = self.client.get(url + "changes/").json()
        assert page["topics"][0]["revision"] == 2
        assert page["topics"][0]["state"]["tasks"][0]["id"] == task
        assert self.client.get(url + "changes/", {"cursor": page["cursor"]}).json()["topics"] == []

        other = str(uuid4())
        create = {"kind": "CreateTopicWithoutSort", "name": "Churn", "mission": "Explain churn"}
        more = [{"id": str(uuid4()), "topic": other, "command": create}]
        more += [
            {
                "id": str(uuid4()),
                "topic": (topic, other)[n % 2],
                "command": {"kind": "AddConfiguredTask", "id": str(uuid4()), "title": f"Task {n}", "start": False},
            }
            for n in range(70)
        ]
        for start in range(0, len(more), 64):
            self.client.post(url + "commands/", {"commands": more[start : start + 64]}, format="json")
        replayed, cursor, pages = {}, 0, 0
        while True:
            page = self.client.get(url + "changes/", {"cursor": cursor}).json()
            replayed.update({snapshot["state"]["topic"]["id"]: snapshot for snapshot in page["topics"]})
            cursor, pages = page["cursor"], pages + 1
            if not page["more"]:
                break
        compact = self.client.get(url + "changes/", {"cursor": 0, "compact": "1"}).json()
        assert pages > 1
        assert (compact["cursor"], compact["more"]) == (cursor, False)
        assert {snapshot["state"]["topic"]["id"]: snapshot for snapshot in compact["topics"]} == replayed

    def test_repository_attachment_replay_and_detach(self) -> None:
        topic_id, create_id = uuid4(), uuid4()
        create = {
            "kind": "CreateTopicWithoutSort",
            "name": "Source review",
            "mission": "Review https://github.com/example/first/pull/7",
        }
        apply_command(self.team.id, self.user, create_id, topic_id, create)
        apply_command(self.team.id, self.user, create_id, topic_id, create)
        topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
        assert topic.state["topic"]["context_sources"] == []
        topic.conversation_id = uuid4()
        topic.save(update_fields=["conversation_id"])
        source = {
            "id": str(uuid4()),
            "key": "example/second",
            "label": "example/second",
            "connection": "github",
            "kind": "repository",
        }
        add = {"kind": "AddContextSource", "source": source}
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=False):
            with self.assertRaises(ValidationError):
                apply_command(self.team.id, self.user, uuid4(), topic_id, add)
        topic.refresh_from_db()
        assert topic.state["topic"]["context_sources"] == []
        assert topic.conversation_id is not None
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=True):
            apply_command(self.team.id, self.user, uuid4(), topic_id, add)
        topic.refresh_from_db()
        assert topic.state["topic"]["context_sources"] == [source]
        assert topic.conversation_id is not None
        apply_command(
            self.team.id, self.user, uuid4(), topic_id, {"kind": "RemoveContextSource", "source": source["id"]}
        )
        topic.refresh_from_db()
        assert topic.state["topic"]["context_sources"] == []

    @parameterized.expand([(False,), (True,)])
    def test_mission_repository_requires_owner_approval(self, pick_model: bool) -> None:
        topic_id = uuid4()
        mission = "Review https://github.com/example/atlas"
        if pick_model:
            mission += (
                " and keep the weekly report useful for the people who plan the next release."
                " Check the existing notes and describe the changes in plain language."
                " Track page views separately from the work on the repository."
            )
        base = f"/api/projects/{self.team.pk}/hogs/v1/"
        snapshot_url = f"{base}topics/{topic_id}/"

        send = partial(self._send, topic_id)

        create = api.create_and_run_task
        preferred_model = "claude-haiku-5-5"
        if not pick_model:
            self.organization.available_product_features = [
                {"key": AvailableFeature.POSTHOG_CODE_USAGE, "name": "PostHog Code usage"}
            ]
            self.organization.save(update_fields=["available_product_features"])
            update_user_ai_run_preferences(
                self.team.pk, self.user.pk, runtime_adapter="claude", model=preferred_model, reasoning_effort="low"
            )
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch(
                "products.hogs.backend.chat.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ) as start,
        ):
            send(
                {
                    "kind": "CreateTopicWithoutSort" if pick_model else "CreateTopic",
                    "name": "Source review",
                    "mission": mission,
                }
            )
            if pick_model:
                start.assert_not_called()
                models_url = snapshot_url + "models/"
                model = self.client.get(models_url).json()["models"][0]["model"]
                changed = self.client.put(models_url, {"model": model}, format="json")
                assert changed.json()["selected"] == model
                send({"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": mission})
                assert start.call_args.kwargs["options"].model == model
            start.assert_called_once()
            assert FIRST_TURN_PROMPT in start.call_args.kwargs["description"]
        turn = ChatTurn.objects.for_team(self.team.pk).get(topic_id=topic_id)
        if not pick_model:
            choices = self.client.get(snapshot_url + "models/").json()
            assert (choices["selected"], choices["default_model"], choices["default_effort"]) == (
                None,
                preferred_model,
                "low",
            )
            run = self.run_details(turn.run_id)
            assert (run.state["model"], run.state["reasoning_effort"]) == (preferred_model, "low")
            assert '"model": "claude-haiku-5-5", "reasoning_effort": "low"' in start.call_args.kwargs["description"]
        recap = "I can review the repository."
        agent = {
            "team": self.team,
            "user": self.user,
            "task_id": turn.topic.conversation_id,
            "topic_id": topic_id,
            "effect": "ask",
            "action": "",
        }
        if pick_model:
            insight = Insight.objects.create(team=self.team, name="Page views", query=default_pageview_query())
            with pytest.raises(ValidationError, match="one sentence of at most 120 characters"):
                hogs_api.add_topic_context(**agent, kind="mission", text=mission)
            hogs_api.add_topic_context(**agent, kind="mission", text="Own source reviews.")
            rule_args = {**agent, "kind": "rule", "effect": "deny"}
            hogs_api.add_topic_context(**{**rule_args, "action": "github-other-repositories"}, text="example/atlas")
            hogs_api.add_topic_context(
                **agent, kind="fact", origin="owner_said", text="You want to merge pull requests yourself."
            )
            for text in ("Improve page views " + "steadily " * 9, "Improve page views, because we need record growth"):
                with pytest.raises(ValidationError, match="up to 90 characters|one short clause"):
                    hogs_api.add_topic_context(
                        **agent,
                        kind="goal",
                        text=text,
                        insight_short_id=insight.short_id,
                        role="primary",
                        better_when="up",
                    )
            hogs_api.add_topic_context(
                **agent,
                kind="goal",
                text="Improve page views",
                insight_short_id=insight.short_id,
                role="primary",
                better_when="up",
                period="day",
            )
            recap = "blocked: I need approval to link the repository."
        hogs_api.add_topic_context(**agent, kind="repository_access", text="example/atlas")

        def repository_cards() -> list[dict]:
            return [
                row["need"]
                for row in self.client.get(snapshot_url).json()["state"]["threads"]
                if row.get("need", {}).get("kind") == "repository"
            ]

        [card] = repository_cards()
        assert card["status"] == "open" and card["options"][0]["label"] == "Allow this repository"
        assert card["source"] == str(turn.message_id)

        def allow_repository() -> None:
            with (
                patch("products.hogs.backend.replication.personal_repository_available", return_value=True),
                patch.object(api, "run_task") as resume_after_link,
            ):
                send({"kind": "ResolveNeed", "need_id": card["id"], "option": "choice_0"})
                resume_after_link.assert_not_called()
            [receipt] = repository_cards()
            assert (receipt["id"], receipt["opened_at"]) == (card["id"], card["opened_at"])
            assert receipt["status"] == "resolved" and receipt["resolution"]["message"] == "Linked the repository."

        if not pick_model:
            assert turn.finished_at is None
            allow_repository()
        output = {"reply": recap}
        Draft202012Validator(start.call_args.kwargs["options"].output_schema).validate(output)
        complete_task_run(
            team_id=self.team.pk,
            run_id=turn.run_id,
            output=output,
        )
        finish_turn(turn.run_id, self.team.pk)
        topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
        assert topic.mission == topic.state["topic"]["mission"] == ("Own source reviews." if pick_model else "")
        assert len(topic.state["topic"]["goals"]) == int(pick_model)
        reply = topic.state["threads"][0]["outcomes"][-1]["Reply"]["text"]
        if pick_model:
            assert reply == "Mission: Own source reviews.\nI’ll only change code in example/atlas."
            state = self.client.get(snapshot_url).json()["state"]
            assert [rule["effect"] for rule in state["topic"]["rules"]] == [{"Deny": "github-other-repositories"}]
            [fact] = state["topic"]["facts"]
            assert (fact["text"], fact["provenance"]["fact_origin"], fact["provenance"]["thread"]) == (
                "You want to merge pull requests yourself.",
                "owner_said",
                str(turn.message_id),
            )
            assert any(
                "Learned “You want to merge pull requests yourself.”" in row["Reply"]["text"]
                for row in state["threads"][0]["outcomes"]
            )
            assert sum("Own source reviews" in row["Reply"]["text"] for row in state["threads"][0]["outcomes"]) == 1
        else:
            assert reply == recap
        assert topic.turns.count() == 1
        if pick_model:
            assert not topic.state["topic"]["context_sources"]
            assert repository_cards() == [card]
            repeated_message = str(uuid4())
            with patch("products.hogs.backend.chat.check_access"):
                send(
                    {
                        "kind": "Chat",
                        "message_id": repeated_message,
                        "task_id": str(uuid4()),
                        "text": "Use EXAMPLE/ATLAS.",
                    }
                )
            repeated = hogs_api.add_topic_context(**agent, kind="repository_access", text="EXAMPLE/ATLAS")
            assert repeated["text"] == "No new repository request was needed."
            repeated_run = topic.turns.get(message_id=repeated_message).run_id
            complete_task_run(team_id=self.team.pk, run_id=repeated_run, output=output)
            finish_turn(repeated_run, self.team.pk)
            assert repository_cards() == [card]
            allow_repository()
        topic.refresh_from_db()
        assert [w["key"] for w in topic.state["topic"]["context_sources"]] == ["example/atlas"]
        [receipt] = repository_cards()
        assert receipt["id"] == card["id"] and receipt["status"] == "resolved"
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch.object(api, "run_task", return_value=SimpleNamespace(run_id=uuid4())) as resume,
        ):
            send({"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": "What happened?"})
        context = resume.call_args.kwargs["validated_data"]["pending_user_message"]
        assert FIRST_TURN_PROMPT not in context
        assert "What happened?" in context

    def test_chat_creates_one_posthog_task_and_applies_its_reply(self) -> None:
        url = f"/api/projects/{self.team.pk}/hogs/v1/"
        topic, message = str(uuid4()), str(uuid4())
        commands = [
            {
                "id": str(uuid4()),
                "topic": topic,
                "command": {"kind": "CreateTopicWithoutSort", "name": "Activation", "mission": "Explain dropoff"},
            },
            {
                "id": str(uuid4()),
                "topic": topic,
                "command": {"kind": "Chat", "message_id": message, "task_id": str(uuid4()), "text": "What changed?"},
            },
        ]
        create = api.create_and_run_task
        with (
            patch(
                "products.hogs.backend.chat.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ),
            patch("products.hogs.backend.chat.usage.task_run_usage_limited", return_value=False),
            patch(
                "products.hogs.backend.chat.access.get_desktop_access_decision",
                return_value=access.DesktopAccessDecision.ALLOWED,
            ),
        ):
            result = self.client.post(url + "commands/", {"commands": commands}, format="json")
            assert result.status_code == 200, result.content
            assert [r["status"] for r in result.json()["results"]] == ["applied", "applied"], result.content
            assert self.client.post(url + "commands/", {"commands": commands}, format="json").json() == result.json()
        turn = ChatTurn.objects.for_team(self.team.pk).get(topic_id=topic)
        steer_message = str(uuid4())

        def follow_up(steer: bool) -> dict:
            chat = {"kind": "Chat", "message_id": steer_message, "task_id": str(uuid4()), "text": "Only paid plans"}
            body = {"commands": [{"id": str(uuid4()), "topic": topic, "command": chat, "steer": steer}]}
            return self.client.post(url + "commands/", body, format="json").json()["results"][0]

        with (
            patch("products.hogs.backend.chat.usage.task_run_usage_limited", return_value=False),
            patch(
                "products.hogs.backend.chat.access.get_desktop_access_decision",
                return_value=access.DesktopAccessDecision.ALLOWED,
            ),
            patch("products.hogs.backend.chat.api.signal_task_run_user_message", return_value=True) as signal,
        ):
            assert follow_up(steer=False)["status"] == "retry"
            signal.assert_not_called()
            assert follow_up(steer=True)["status"] == "applied"
        assert signal.call_args.args[0] == turn.run_id
        assert signal.call_args.kwargs["content"].endswith("Only paid plans")
        assert signal.call_args.kwargs["steer"] is True
        run = self.run_details(turn.run_id)
        assert run.created_at is not None
        events = [
            {"notification": {"method": "session/update", "params": {"update": update}}}
            for update in (
                {"sessionUpdate": "tool_call", "toolCallId": "query", "title": "Read insight"},
                {"sessionUpdate": "tool_call_update", "toolCallId": "query", "status": "completed"},
                {"sessionUpdate": "tool_call", "toolCallId": "output", "title": "StructuredOutput"},
            )
        ]
        complete_task_run(
            team_id=self.team.pk,
            run_id=turn.run_id,
            output={"reply": "Use `where internal_dataset = fixture_key` to reproduce this."},
        )
        with (
            patch.object(api, "read_task_run_history", return_value=events),
            patch.object(timezone, "now", return_value=run.created_at + timedelta(seconds=42)),
        ):
            finish_turn(turn.run_id, self.team.pk)
        finish_turn(turn.run_id, self.team.pk)
        state = self.client.get(url + "topics/" + topic + "/").json()
        assert state["state"]["topic"]["mission"] == ""
        page = HogChangesSerializer(data=self.client.get(url + "changes/?compact=true").json())
        assert page.is_valid(), page.errors
        [changed] = page.validated_data["topics"]
        feed_reply = next(row["outcomes"] for row in changed["state"]["threads"] if row["id"] == UUID(steer_message))
        threads = {thread["id"]: thread for thread in state["state"]["threads"]}
        assert threads[message]["state"] == "Handled"
        assert threads[message]["outcomes"] == []
        assert (
            threads[steer_message]["outcomes"]
            == feed_reply
            == [
                {
                    "Reply": {
                        "to": "User",
                        "text": "Use `where internal_dataset = fixture_key` to reproduce this.",
                        "at": ANY,
                        "run": str(turn.run_id),
                        "steps_count": 1,
                        "work_duration_seconds": 42,
                    }
                }
            ]
        )
        assert not ChatTurn.objects.for_team(self.team.pk).filter(topic_id=topic, finished_at=None).exists()

    @parameterized.expand([("accepted",), ("unavailable",)])
    def test_stop_records_the_request_before_cancelling_a_queued_run(self, outcome: str) -> None:
        url = f"/api/projects/{self.team.pk}/hogs/v1/"
        topic, message = str(uuid4()), str(uuid4())
        chat = {"kind": "Chat", "message_id": message, "task_id": str(uuid4()), "text": "What changed?"}
        commands = [
            {
                "id": str(uuid4()),
                "topic": topic,
                "command": {"kind": "CreateTopicWithoutSort", "name": "A", "mission": ""},
            },
            {"id": str(uuid4()), "topic": topic, "command": chat},
        ]
        create = api.create_and_run_task
        with (
            patch(
                "products.hogs.backend.chat.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ),
            patch("products.hogs.backend.chat.usage.task_run_usage_limited", return_value=False),
            patch(
                "products.hogs.backend.chat.access.get_desktop_access_decision",
                return_value=access.DesktopAccessDecision.ALLOWED,
            ),
        ):
            assert self.client.post(url + "commands/", {"commands": commands}, format="json").status_code == 200
        assert self.client.get(url + f"topics/{topic}/").json()["live"] == {"threads": [message], "tasks": []}
        with (
            patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=(outcome, None)),
            self.captureOnCommitCallbacks(execute=True),
        ):
            stopped = self.client.post(url + f"topics/{topic}/threads/{message}/stop/")
        assert stopped.status_code == 200, stopped.content
        snapshot = self.client.get(url + f"topics/{topic}/").json()
        thread = next(thread for thread in snapshot["state"]["threads"] if thread["id"] == message)
        if outcome == "accepted":
            assert snapshot["live"] == {"threads": [], "tasks": []}
            assert (thread["state"], thread["outcomes"]) == (
                "Handled",
                [
                    {
                        "Reply": {
                            "to": "User",
                            "text": "Stopped.",
                            "at": ANY,
                            "run": ANY,
                            "steps_count": 0,
                            "work_duration_seconds": ANY,
                        }
                    }
                ],
            )
        else:
            assert stopped.json() == {"status": "stopping", "reason": "Stop requested. Some runs are still stopping."}
            assert snapshot["live"]["threads"] == [message]
            with (
                patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)),
                patch.object(reconcile_topic_tasks, "delay", side_effect=reconcile_topic_tasks.run),
            ):
                schedule_delegated_task_recovery()
            assert self.client.get(url + f"topics/{topic}/").json()["live"]["threads"] == []

    def test_file_history_survives_a_competing_offline_write(self) -> None:
        topic = Topic.objects.for_team(self.team.id).create(
            team=self.team, owner=self.user, title="Files", mission="Review"
        )
        url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{topic.pk}/files/notes/readme.txt/"
        for base, data in [(0, b"draft"), (1, b"accepted"), (1, b"offline")]:
            key = str(uuid4())
            for _ in range(2):
                response = self.client.put(
                    url,
                    data,
                    content_type="application/octet-stream",
                    HTTP_IDEMPOTENCY_KEY=key,
                    HTTP_X_HOGS_BASE_REVISION=str(base),
                )
                assert response.status_code == 200, response.content
                assert response.content == data
                assert response["x-hogs-revision"]
        assert response["x-hogs-conflict-head"] == "2"
        assert self.client.get(url).content == b"accepted"
        assert self.client.get(url, {"revision": 3}).content == b"offline"
        topic.refresh_from_db()
        assert any(thread["key"] == "file-review/3/notes/readme.txt" for thread in topic.state["threads"])

    def test_read_only_device_cannot_upload(self) -> None:
        topic = Topic.objects.for_team(self.team.pk).create(
            team=self.team, owner=self.user, title="Scoped", mission="Read"
        )
        self.client.logout()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + self.create_personal_api_key_with_scopes(["hogs:read"]))
        url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{topic.pk}/files/"
        assert self.client.get(url).status_code == 200
        assert (
            self.client.put(url + "example.txt/", b"example", content_type="application/octet-stream").status_code
            == 403
        )

    def test_agent_board_task_runs_only_when_started(self) -> None:
        url = f"/api/projects/{self.team.pk}/hogs/v1/"
        topic, item = str(uuid4()), str(uuid4())

        send = partial(self._send, topic)

        send({"kind": "CreateTopicWithoutSort", "name": "Board", "mission": "Investigate trends"})
        send({"kind": "AddConfiguredTask", "id": item, "title": "Explain activation", "start": False})
        assert not BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic).exists()
        create = api.create_and_run_task
        with (
            patch("products.hogs.backend.board.check_access"),
            patch(
                "products.hogs.backend.board.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ),
        ):
            send({"kind": "StartTask", "task": item})
        job = BoardRun.objects.for_team(self.team.pk).get(topic_id=topic, item_id=item)
        followup_url = url + f"topics/{topic}/tasks/{item}/messages/"
        message = {"text": "Please include signups.", "id": str(uuid4())}
        with (
            patch("products.hogs.backend.board.check_access"),
            patch.object(api, "signal_task_run_user_message", return_value=True) as deliver,
            self.captureOnCommitCallbacks(execute=True),
        ):
            assert self.client.post(followup_url, message).status_code == 200
            assert self.client.post(followup_url, message).status_code == 200
            deliver.assert_not_called()
        assert deliver.call_args_list
        assert {call.kwargs["message_id"] for call in deliver.call_args_list} == {message["id"]}
        assert len(deliver.call_args_list) == 1
        complete_task_run(team_id=self.team.pk, run_id=job.run_id, output={"reply": "Signup volume rose."})
        finish_board(job.run_id, self.team.pk)
        row = self.client.get(url + f"topics/{topic}/").json()["state"]["tasks"][0]
        assert (row["column"], row["result"]) == ("Done", "Signup volume rose.")
        conversation_url = url + f"topics/{topic}/tasks/{item}/conversation/"
        conversation = self.client.get(conversation_url)
        assert conversation.status_code == 200, conversation.content
        assert conversation.json()["brief"] == "Explain activation"
        assert [attempt["reply"] for attempt in conversation.json()["attempts"]] == ["Signup volume rose."]
        with (
            patch("products.hogs.backend.board.check_access"),
        ):
            message = self.client.post(url + f"topics/{topic}/tasks/{item}/messages/", {"text": "Which week?"})
        assert message.status_code == 200, message.content
        followup = BoardRun.objects.for_team(self.team.pk).exclude(pk=job.pk).get(topic_id=topic, item_id=item)
        assert followup.task_id == job.task_id
        assert self.run_details(followup.run_id).state["pending_user_message"] == "Which week?"
        with (
            patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)),
            self.captureOnCommitCallbacks(execute=True),
        ):
            send({"kind": "StopWork", "task": item})
        complete_task_run(team_id=self.team.pk, run_id=followup.run_id, output={"reply": "Late answer."})
        finish_board(followup.run_id, self.team.pk)
        state = self.client.get(url + f"topics/{topic}/").json()["state"]
        row = state["tasks"][0]
        assert (row["column"], row["result"]) == ("NeedsYou", "Run cancelled by person.")
        assert any(thread["summary"] == "Stopped “Explain activation”." for thread in state["threads"])
        stopped = self.client.get(conversation_url).json()["attempts"][-1]
        assert (stopped["status"], stopped["reply"]) == ("cancelled", None)
        with patch("products.hogs.backend.board.check_access"):
            send({"kind": "SendBack", "task": item, "expected_review": row["review_version"], "note": "Use May."})
        retry = BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic, item_id=item).latest("id")
        assert retry.pk != followup.pk
        retry_state = self.run_details(retry.run_id).state
        assert retry_state["pending_user_message"] == "Use May."
        assert retry_state["resume_from_run_id"] == str(job.run_id)
        for amount in (0, 0.001):
            rejected = send({"kind": "SetBudget", "weekly_usd": amount}, expected="rejected")
            assert rejected["reason"] == "Enter a weekly budget of at least $1, or choose Unlimited."
        send({"kind": "SetBudget", "weekly_usd": 1})
        blocked = str(uuid4())
        text = "Which week?"
        measured = SimpleNamespace(
            run_id=job.run_id,
            created_at=timezone.now(),
            cost_microusd=0,
            compute_cost_microusd=1_250_000,
            complete=False,
        )
        with (
            patch("products.hogs.backend.budget.cache.get_or_set", side_effect=lambda _, load, **kwargs: load()),
            patch("products.hogs.backend.budget.get_task_runs_spend", return_value=[measured]),
            patch.object(api, "create_and_run_task") as create_blocked,
        ):
            send({"kind": "AddConfiguredTask", "id": blocked, "title": "Check usage"})
            send({"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": text})
            budget = self.client.get(url + f"topics/{topic}/budget/").json()
        create_blocked.assert_not_called()
        snapshot = self.client.get(url + f"topics/{topic}/").json()
        task = next(item for item in snapshot["state"]["tasks"] if item["id"] == blocked)
        assert (task["column"], task["result"]) == ("NeedsYou", "The weekly budget is used.")
        thread = next(
            thread
            for thread in snapshot["state"]["threads"]
            if thread["messages"] and thread["messages"][0]["text"] == text
        )
        assert thread["messages"][0]["text"] == text
        assert any(thread.get("need", {}).get("kind") == "budget" for thread in snapshot["state"]["threads"])
        assert thread["outcomes"][0]["Reply"]["text"].startswith("The weekly budget is used. It resets on Monday")
        assert (budget["limit_usd"], budget["spent_usd"], budget["complete"]) == (1, 1.25, False)

    @parameterized.expand([("typed", True), ("plain_text", False)])
    @override_settings(TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED=True)
    def test_main_chat_routes_a_targeted_answer_to_the_waiting_board_task(self, _name: str, typed: bool) -> None:
        topic_id, task_id = uuid4(), uuid4()
        root = f"/api/projects/{self.team.pk}/hogs/v1/"
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])

        send = partial(self._send, topic_id, expected=None)

        def state() -> dict:
            return self.client.get(root + f"topics/{topic_id}/").json()["state"]

        create = api.create_and_run_task
        with (
            patch("products.hogs.backend.board.check_access"),
            patch.object(api, "create_and_run_task", side_effect=lambda **kw: create(**kw, start_workflow=False)),
        ):
            assert send({"kind": "CreateTopicWithoutSort", "name": "Research", "mission": ""})["status"] == "applied"
            assert (
                send({"kind": "AddConfiguredTask", "id": str(task_id), "title": "Check dates"})["status"] == "applied"
            )
            original = BoardRun.objects.for_team(self.team.pk).get(topic_id=topic_id, item_id=task_id)
            details = "I checked the saved insight.\n\n- It uses the project time zone."
            output = {"question": "Which dates?", "details": details} if typed else {"reply": f"Which dates? {details}"}
            complete_task_run(team_id=self.team.pk, run_id=original.run_id, output={**output, "needs_input": True})
            finish_board(original.run_id, self.team.pk)
            [card] = [row for row in state()["threads"] if row.get("need", {}).get("status") == "open"]
            assert card["key"].startswith("chat-event:")
            assert (card["need"]["question"], card["need"]["details"]) == ("Which dates?", details)
            message = {
                "kind": "Chat",
                "message_id": str(uuid4()),
                "task_id": str(uuid4()),
                "need_id": card["need"]["id"],
                "text": "November",
            }
            assert send({**message, "need_id": str(uuid4())})["status"] == "rejected"
            assert BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic_id, item_id=task_id).count() == 1
            key = uuid4()
            assert send(message, key=key)["status"] == "applied"
            assert send(message, key=key)["status"] == "applied"
            assert send({**message, "message_id": str(uuid4())})["status"] == "rejected"
            assert BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic_id, item_id=task_id).count() == 2
            assert not ChatTurn.objects.for_team(self.team.pk).filter(topic_id=topic_id).exists()

        resumed = BoardRun.objects.for_team(self.team.pk).filter(topic_id=topic_id, item_id=task_id).latest("id")
        assert "November" in self.run_details(resumed.run_id).state["pending_user_message"]
        closed = next(row for row in state()["threads"] if row["id"] == card["id"])
        assert closed["need"]["status"] == "resolved"
        assert closed["outcomes"][-1]["Reply"]["text"] == "Passed your answer to the task."
        complete_task_run(
            team_id=self.team.pk, run_id=resumed.run_id, output={"reply": "Checked November.", "needs_input": False}
        )
        finish_board(resumed.run_id, self.team.pk)
        assert any(
            row["key"].startswith("chat-event:") and "Checked November." in row["summary"] for row in state()["threads"]
        )

    def test_offline_child_question_answer_and_recovery(self) -> None:
        topic_id, message_id = uuid4(), uuid4()
        apply_command(
            self.team.pk,
            self.user,
            uuid4(),
            topic_id,
            {"kind": "CreateTopicWithoutSort", "name": "Research", "mission": "Review the chart"},
        )
        original_create = api.create_and_run_task
        with (
            override_settings(TASKS_WORKFLOW_DISPATCH_OUTBOX_ENABLED=True),
            patch.object(
                api, "create_and_run_task", side_effect=lambda **kw: original_create(**kw, start_workflow=False)
            ),
            patch("products.hogs.backend.chat.usage.task_run_usage_limited", return_value=False),
            patch(
                "products.hogs.backend.chat.access.get_desktop_access_decision",
                return_value=access.DesktopAccessDecision.ALLOWED,
            ),
        ):
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {"kind": "Chat", "message_id": str(uuid4()), "task_id": str(uuid4()), "text": "Review the chart"},
            )
            setup_turn = ChatTurn.objects.for_team(self.team.pk).get(topic_id=topic_id)
            complete_task_run(team_id=self.team.pk, run_id=setup_turn.run_id, output={"reply": "Ready to investigate."})
            finish_turn(setup_turn.run_id, self.team.pk)
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "Chat",
                    "message_id": str(message_id),
                    "task_id": str(uuid4()),
                    "text": "Investigate the chart.",
                },
            )
            topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
            parent = topic.turns.get(message_id=message_id)
            child = spawn_child(
                team=self.team,
                user=self.user,
                topic_id=topic_id,
                parent_task_id=topic.conversation_id,
                parent_run_id=parent.run_id,
                request_id=uuid4(),
                title="Check date ranges",
                instructions="Compare the chart windows",
            )
            sibling = spawn_child(
                team=self.team,
                user=self.user,
                topic_id=topic_id,
                parent_task_id=topic.conversation_id,
                parent_run_id=parent.run_id,
                request_id=uuid4(),
                title="Check volume",
                instructions="Count signups",
            )
            wait_for_children(
                team=self.team,
                user=self.user,
                topic_id=topic_id,
                parent_task_id=topic.conversation_id,
                parent_run_id=parent.run_id,
                request_id=uuid4(),
                item_ids=[UUID(child["item_id"]), UUID(sibling["item_id"])],
            )
            complete_task_run(team_id=self.team.pk, run_id=parent.run_id, output={"reply": "Checking."})
            complete_task_run(
                team_id=self.team.pk,
                run_id=sibling["run_id"],
                output={"reply": "Volume is stable.", "needs_input": False},
            )
            reconcile_topic_tasks(self.team.pk, str(topic_id))
            assert topic.turns.count() == 2
            complete_task_run(
                team_id=self.team.pk, run_id=child["run_id"], output={"reply": "Which week?", "needs_input": True}
            )
            with patch.object(reconcile_topic_tasks, "delay", side_effect=reconcile_topic_tasks.run):
                schedule_delegated_task_recovery()
                schedule_delegated_task_recovery()
            parent_question = topic.turns.get(target_message_id=message_id)
            delivered = self.run_details(parent_question.run_id)
            assert "Volume is stable." in delivered.state["pending_user_message"]
            assert "Which week?" in delivered.state["pending_user_message"]
            assert child["run_id"] in delivered.state["pending_user_message"]
            complete_task_run(team_id=self.team.pk, run_id=parent_question.run_id, output={"reply": "Which week?"})
            finish_turn(parent_question.run_id, self.team.pk)
            answer_message_id = uuid4()
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {"kind": "Chat", "message_id": str(answer_message_id), "task_id": str(uuid4()), "text": "Last week"},
            )
            answer_turn = topic.turns.get(message_id=answer_message_id)
            topic.refresh_from_db()
            [question] = [
                row["need"]
                for row in topic.state["threads"]
                if row.get("need", {}).get("source") == child["item_id"] and row["need"]["status"] == "open"
            ]
            args = {
                "team": self.team,
                "user": self.user,
                "parent_task_id": topic.conversation_id,
                "parent_run_id": answer_turn.run_id,
                "topic_id": topic_id,
                "need_id": UUID(question["id"]),
                "option": "answer",
            }
            with self.assertRaisesMessage(PermissionDenied, "Exactly one item must be open"):
                respond_to_need(**{**args, "need_id": uuid4()})
            result = respond_to_need(**args)
            assert respond_to_need(**args) == result
            child_run = topic.board_runs.filter(item_id=child["item_id"]).latest("id")
            assert str(child_run.task_id) == child["task_id"]
            assert self.run_details(child_run.run_id).state["pending_user_message"].endswith("Last week")
            complete_task_run(team_id=self.team.pk, run_id=answer_turn.run_id, output={"reply": "Following up."})
            complete_task_run(
                team_id=self.team.pk,
                run_id=child_run.run_id,
                output={"reply": "The windows match.", "needs_input": False},
            )
            reconcile_topic_tasks(self.team.pk, str(topic_id))
            resumed = topic.turns.last()
            assert resumed.target_message_id == message_id
            assert "The windows match." in self.run_details(resumed.run_id).state["pending_user_message"]
            complete_task_run(
                team_id=self.team.pk, run_id=resumed.run_id, output={"reply": "Both weeks use the same dates."}
            )
            reconcile_topic_tasks(self.team.pk, str(topic_id))
            topic.refresh_from_db()
            thread = next(thread for thread in topic.state["threads"] if thread["id"] == str(message_id))
            assert thread["outcomes"][-1] == {
                "Reply": {
                    "to": "User",
                    "text": "Both weeks use the same dates.",
                    "at": ANY,
                    "run": str(resumed.run_id),
                    "steps_count": 0,
                    "work_duration_seconds": ANY,
                }
            }
            assert next(item for item in topic.state["tasks"] if item["id"] == child["item_id"])["column"] == "Done"
            followup = uuid4()
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "Chat",
                    "message_id": str(followup),
                    "task_id": str(uuid4()),
                    "text": "Say that again in one short sentence.",
                },
            )
            run = self.run_details(topic.turns.get(message_id=followup).run_id)
            prompt = run.state["pending_user_message"]
            assert (
                'Person: "Investigate the chart."\nHog (your final reply): "Both weeks use the same dates."' in prompt
            )
            assert 'Person: "Last week"\nHog (your final reply): "Following up."' in prompt
            assert (
                'Current requests from this turn: [{"kind": "question", "question": "Which week?", '
                '"status": "resolved", "choice": "answer"}]' in prompt
            )
            assert "Passed your answer to the task." not in prompt
            assert "resume_from_run_id" not in run.state
