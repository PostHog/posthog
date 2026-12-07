from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from json import dumps, loads
from os import environ
from types import SimpleNamespace
from uuid import UUID, uuid4

from unittest.mock import patch

from django.utils import timezone

from jsonschema import Draft202012Validator
from parameterized import parameterized
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request

from posthog.api.services.query import ExecutionMode
from posthog.test.insight_queries import default_pageview_query

from products.hogs.backend import (
    goal_scout_runs as goal_scouts,
    report_turns,
)
from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import finish_turn, run_saved
from products.hogs.backend.facade import api as hogs_api
from products.hogs.backend.goal_checks import check_goals
from products.hogs.backend.models import BoardRun, ChatTurn, Topic
from products.hogs.backend.replication import apply_command
from products.hogs.backend.tasks import reconcile_topic_tasks, schedule_delegated_task_recovery
from products.hogs.backend.tasks.tasks import poll_watch_reports
from products.hogs.backend.topic_domain.needs import reply_context
from products.mcp_store.backend.facade.contracts import MemberServerStatus
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.facade import api as signals
from products.signals.backend.facade.testing import create_source_scout, file_scout_report
from products.tasks.backend.facade import api
from products.tasks.backend.facade.testing import complete_task_run

from . import conftest


class TestTopicGoals(conftest.TopicsTestCase):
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
        [watch_notice] = [
            row["Reply"] for row in setup_thread["outcomes"] if row["Reply"]["text"].startswith("Set up the Scout")
        ]
        assert watch_notice["system"] and watch_notice["text"] == "Set up the Scout “Activation watch”."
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
            "Set up the Scout “Activation watch”.",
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
            self._assert_goal_status_chat(topic, send, url)
            with patch("products.hogs.backend.goal_queries.process_query_dict", side_effect=query_results):
                check_goals(self.team.pk, self.user.pk, topic_id, now=now + timedelta(days=5))
            refreshed = self.client.get(context_url).json()["context"]["goal_status"][0]
            assert refreshed["current"] == "check"
            assert refreshed["last_measurement"] == status["last_measurement"]

            self._assert_stop_goal_research(topic, topic_id, primary, empty_trigger, send, url)

    def _assert_goal_status_chat(self, topic: Topic, send: Callable[[dict], dict], url: str) -> None:
        message_id = str(uuid4())
        with patch("products.hogs.backend.chat.check_access"):
            send({"kind": "Chat", "message_id": message_id, "task_id": str(uuid4()), "text": "How is my goal doing?"})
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
        mixed_reply = next(row for row in state["threads"] if row["id"] == message_id)["outcomes"][-1]["Reply"]["text"]
        assert mixed_reply == f"{reply}\n\nThe insight counts signups."

    def _assert_stop_goal_research(
        self, topic: Topic, topic_id: UUID, primary: str, empty_trigger: dict, send: Callable[[dict], dict], url: str
    ) -> None:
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
