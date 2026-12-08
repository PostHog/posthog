from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from unittest.mock import ANY, patch

from django.test import override_settings
from django.utils import timezone

from jsonschema import Draft202012Validator
from parameterized import parameterized
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.constants import AvailableFeature
from posthog.test.insight_queries import default_pageview_query

from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import FIRST_TURN_PROMPT, finish_turn
from products.hogs.backend.delegation import respond_to_need, spawn_child, wait_for_children
from products.hogs.backend.facade import api as hogs_api
from products.hogs.backend.models import BoardRun, ChatTurn, Topic
from products.hogs.backend.presentation.replica_serializers import HogChangesSerializer
from products.hogs.backend.replication import apply_command
from products.hogs.backend.task_profiles import HOGS_CHAT, HOGS_MCP_SCOPES
from products.hogs.backend.tasks import reconcile_topic_tasks, schedule_delegated_task_recovery
from products.mcp_store.backend.facade.contracts import MemberServerStatus
from products.product_analytics.backend.facade.models import Insight
from products.tasks.backend.facade import access, api
from products.tasks.backend.facade.ai_run_defaults import update_user_ai_run_preferences
from products.tasks.backend.facade.testing import complete_task_run, mock_gateway_model_listing

from . import conftest


class TestTopicChatAndTasks(conftest.TopicsTestCase):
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

        def permissions() -> list[dict]:
            return self.client.get(root + f"v1/topics/{topic_id}/").json()["state"]["permissions"]

        def message_permissions() -> list[str]:
            return [row["key"] for group in permissions() if group["key"] == "messages" for row in group["rows"]]

        with (
            patch("products.hogs.backend.chat.check_access"),
            patch("products.hogs.backend.board.check_access"),
            patch("products.hogs.backend.connectors.member_server_statuses", side_effect=connections),
        ):
            send({"kind": "CreateTopicWithoutSort", "name": "Sharing", "mission": ""})
            assert message_permissions() == ["user-reply", "topic-reply"]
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
            scopes = self.run_details(continuation.run_id).state["pending_dispatch"]["posthog_mcp_scopes"]
            assert {"insight:write", "hog_flow:write", "hogs_scout:write", "hogs_task:write"} <= set(scopes)
            assert not {"project:write", "organization:write", "feature_flag:write", "cohort:write"} & set(scopes)
            checkpoint(continuation, [installation], "Feedback is connected.")
            send({"kind": "AddConfiguredTask", "id": str(uuid4()), "title": "Check Feedback"})
            board = BoardRun.objects.for_team(self.team.pk).get(topic_id=topic_id)
            assert self.run_details(board.run_id).state["config_snapshot"]["connectors"]["mcp_installation_ids"] == [
                installation
            ]
            context = self.client.get(root + f"topics/{topic_id}/").json()["context"]
            assert context["mcp_servers"][0]["usable_by"] == ["chat", "tasks", "watches"]
            assert context["mcp_servers"][1]["usable_by"] == []
            assert message_permissions() == ["user-reply", "topic-reply", "feedback-reply"]
            group = next(group for group in permissions() if group["key"] == f"connector:{server}")
            assert [(row["value"], row.get("locked", False)) for row in group["rows"]] == [
                ("Allow", False),
                ("Allow", True),
                ("Ask", True),
            ]
            send({"kind": "SetPermission", "key": f"connector:{server}:foreground", "value": "Deny"})
            assert message_permissions() == ["user-reply", "topic-reply"]
            checkpoint(ask("Summarize the feedback"), [], "I cannot use the blocked service.")
            turn = ask("Change the flag.")
            assert "Feature flags: Ask" in self.run_details(turn.run_id).state["pending_user_message"]
            overlapping_turn = ChatTurn.objects.for_team(self.team.pk).create(
                team_id=self.team.pk, topic_id=topic_id, message_id=uuid4(), run_id=uuid4(), text=""
            )
            result = hogs_api.add_topic_context(
                **{**args, "task_id": turn.topic.conversation_id, "kind": "posthog_access", "text": "feature_flags"},
                requesting_run_id=turn.run_id,
            )
            card = need("allow")
            assert card["question"] == "Can I make changes to feature flags?"
            assert card["version"] == result["id"]
            overlapping_turn.delete()
            checkpoint(turn, [], "Please allow changes to feature flags.")
            send({"kind": "ResolveNeed", "need_id": card["id"], "option": "allow"})
            resumed = turn.topic.turns.last()
            assert resumed is not None and resumed.run_id != turn.run_id
            scopes = self.run_details(resumed.run_id).state["pending_dispatch"]["posthog_mcp_scopes"]
            assert "feature_flag:write" in scopes
            assert "cohort:write" not in scopes
            checkpoint(resumed, [], "I can change the flag.")
            send({"kind": "SetPermission", "key": "posthog-access:feature_flags", "value": "Ask"})
            send({"kind": "SetPostHogChanges", "posthog_changes": "allow_all"})
            [changes] = [group["rows"] for group in permissions() if group["key"] == "posthog_changes"]
            assert len(changes) == 7
            assert {row["value"] for row in changes} == {"Ask"}
            assert {row["effective_value"] for row in changes} == {"Allow"}
            turn = ask("Change another flag.")
            state = self.run_details(turn.run_id).state
            assert state["pending_dispatch"]["posthog_mcp_scopes"] == HOGS_MCP_SCOPES
            assert "Feature flags: Allow" in state["pending_user_message"]
            assert "Feature flags: Ask" not in state["pending_user_message"]
            with pytest.raises(ValidationError, match="already allowed"):
                hogs_api.add_topic_context(
                    **{
                        **args,
                        "task_id": turn.topic.conversation_id,
                        "kind": "posthog_access",
                        "text": "feature_flags",
                    },
                    requesting_run_id=turn.run_id,
                )
            checkpoint(turn, [], "I can change the flag.")

            legacy_id = uuid4()
            self._send(legacy_id, {"kind": "CreateTopicWithoutSort", "name": "Legacy chat", "mission": ""})
            legacy = Topic.objects.for_team(self.team.pk).get(pk=legacy_id)
            conversation = api.create_and_run_task(
                team=self.team,
                user_id=self.user.pk,
                profile=HOGS_CHAT,
                title=legacy.title,
                description="Legacy conversation.",
                start_workflow=False,
            )
            assert conversation.latest_run
            legacy.conversation_id = conversation.task_id
            legacy.state["chat_profile"] = HOGS_CHAT.key
            legacy.save(update_fields=["conversation_id", "state"])
            complete_task_run(team_id=self.team.pk, run_id=conversation.latest_run.id, output={"reply": "Ready."})
            ChatTurn.objects.for_team(self.team.pk).create(
                team_id=self.team.pk,
                topic=legacy,
                message_id=uuid4(),
                run_id=conversation.latest_run.id,
                text="Hello",
                finished_at=timezone.now(),
            )
            self._send(legacy.pk, {"kind": "SetPostHogChanges", "posthog_changes": "allow_all"})
            self._send(
                legacy.pk,
                {"kind": "Chat", "text": "Change a flag.", "message_id": str(uuid4()), "task_id": str(uuid4())},
            )
            legacy.refresh_from_db()
            assert legacy.conversation_id == conversation.task_id
            state = self.run_details(legacy.turns.latest("id").run_id).state
            assert "feature_flag:write" in state["pending_dispatch"]["posthog_mcp_scopes"]
            assert "Feature flags: Allow" in state["pending_user_message"]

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
        scopes = run.state["pending_dispatch"]["posthog_mcp_scopes"]
        assert "feature_flag:write" not in scopes
        assert {"insight:write", "hog_flow:write", "hogs_task:write", "hogs_scout:write"} <= set(scopes)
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
            assert state()["open_requests"] == [{**card["need"], "message_id": card["id"]}]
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
            late = send({**message, "message_id": str(uuid4())})
            assert late["status"] == "closed"
            assert (late["closure"]["state"], late["closure"]["option"]) == ("answered", "answer")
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

    @parameterized.expand([("answer",), ("access",), ("stop",), ("dock_answer",)])
    def test_offline_child_question_answer_and_recovery(self, scenario: str) -> None:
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
            if scenario in {"access", "stop"}:
                hogs_api.add_topic_context(
                    team=self.team,
                    user=self.user,
                    task_id=topic.conversation_id,
                    topic_id=topic_id,
                    kind="posthog_access",
                    text="feature_flags",
                    effect="",
                    action="",
                    requesting_run_id=parent.run_id,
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
            if scenario in {"access", "stop"}:
                snapshot_url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{topic_id}/"
                before = self.client.get(snapshot_url).json()
                assert before["live"]["threads"] == [str(message_id)]
                assert [row["kind"] for row in before["state"]["open_requests"]] == ["approval", "question"]
                access_card, question = before["state"]["open_requests"]
                if scenario == "stop":
                    with (
                        patch(
                            "products.tasks.backend.facade.cancellation.cancel_task_run",
                            return_value=("accepted", None),
                        ),
                        self.captureOnCommitCallbacks(execute=True),
                    ):
                        self._send(topic_id, {"kind": "StopWork"})
                    after = self.client.get(snapshot_url).json()
                    assert not after["live"]["threads"]
                    assert after["state"]["open_requests"] == [question]
                    record = next(
                        row["need"] for row in after["state"]["threads"] if row["id"] == access_card["message_id"]
                    )
                    assert record["closure"]["reason"] == "the run stopped"
                else:
                    complete_task_run(
                        team_id=self.team.pk,
                        run_id=parent_question.run_id,
                        output={"reply": "Which week? I'm still waiting for Feature flags approval."},
                    )
                    finish_turn(parent_question.run_id, self.team.pk)
                    assert self.client.get(snapshot_url).json()["state"]["open_requests"] == [access_card, question]
                return
            complete_task_run(team_id=self.team.pk, run_id=parent_question.run_id, output={"reply": "Which week?"})
            finish_turn(parent_question.run_id, self.team.pk)
            if scenario == "dock_answer":
                snapshot_url = f"/api/projects/{self.team.pk}/hogs/v1/topics/{topic_id}/"
                [question] = self.client.get(snapshot_url).json()["state"]["open_requests"]
                self._send(
                    topic_id,
                    {"kind": "ResolveNeed", "need_id": question["id"], "option": "answer", "text": "Last week"},
                )
                child_run = topic.board_runs.filter(item_id=child["item_id"]).latest("id")
                assert self.run_details(child_run.run_id).state["pending_user_message"].endswith("Last week")
                complete_task_run(
                    team_id=self.team.pk,
                    run_id=child_run.run_id,
                    output={"conclusion": "The windows match.", "answered": "yes", "needs_input": False},
                )
                reconcile_topic_tasks(self.team.pk, str(topic_id))
                resumed = topic.turns.get(target_message_id=message_id, finished_at=None)
                pending = self.run_details(resumed.run_id).state["pending_user_message"]
                assert "Last week" in pending
                assert "The windows match." in pending
                complete_task_run(
                    team_id=self.team.pk, run_id=resumed.run_id, output={"reply": "Revised the draft for last week."}
                )
                reconcile_topic_tasks(self.team.pk, str(topic_id))
                assert "Revised the draft for last week." == self._chat_reply(snapshot_url, resumed.run_id)
                assert topic.turns.filter(target_message_id=message_id).count() == 2
                return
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
