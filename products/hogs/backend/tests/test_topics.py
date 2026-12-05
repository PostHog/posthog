from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import ANY, patch

from django.test import override_settings

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from products.hogs.backend.board import finish_board
from products.hogs.backend.chat import finish_turn
from products.hogs.backend.child_input import answer_child
from products.hogs.backend.delegation import spawn_child, wait_for_children
from products.hogs.backend.models import BoardRun, ChatTurn, Topic
from products.hogs.backend.replication import apply_command
from products.hogs.backend.tasks import reconcile_topic_tasks, schedule_delegated_task_recovery
from products.tasks.backend.facade import access, api
from products.tasks.backend.facade.contracts import TaskRunDTO
from products.tasks.backend.facade.testing import complete_task_run


class TestTopics(APIBaseTest):
    def run_details(self, run_id: UUID | str) -> TaskRunDTO:
        run = api.get_task_run(run_id, self.team.pk)
        assert run is not None
        return run

    def test_create_and_read_topic(self) -> None:
        url = f"/api/projects/{self.team.id}/hogs/topics/"
        created = self.client.post(url, {"title": "Activation", "mission": "Explain first-week dropoffs."})
        assert created.status_code == 201, created.content
        topic = Topic.objects.for_team(self.team.id).get(pk=created.json()["id"])
        assert topic.owner_id == self.user.pk
        assert self.client.get(f"{url}{topic.id}/").json()["mission"] == topic.mission
        assert self.client.get(url).json()["results"][0]["id"] == str(topic.pk)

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
                    "command": {"kind": "AddTask", "id": task, "title": "Review onboarding"},
                },
                {"id": str(uuid4()), "topic": topic, "command": {"kind": "RemoveFact", "fact": str(uuid4())}},
            ]
        }
        first = self.client.post(url + "commands/", batch, format="json")
        assert first.status_code == 200, first.content
        assert [r["status"] for r in first.json()["results"]] == ["applied", "applied", "rejected"]
        assert first.json()["results"][2]["reason"] == "This fact no longer exists. Reload and try again."
        assert self.client.post(url + "commands/", batch, format="json").json() == first.json()
        page = self.client.get(url + "changes/").json()
        assert page["topics"][0]["revision"] == 2
        assert page["topics"][0]["state"]["tasks"][0]["id"] == task
        assert self.client.get(url + "changes/", {"cursor": page["cursor"]}).json()["topics"] == []
        assert self.client.get(url + "connections/").json()["connections"][0]["grants"] == [topic]

        other = str(uuid4())
        create = {"kind": "CreateTopicWithoutSort", "name": "Churn", "mission": "Explain churn"}
        more = [{"id": str(uuid4()), "topic": other, "command": create}]
        more += [
            {
                "id": str(uuid4()),
                "topic": (topic, other)[n % 2],
                "command": {"kind": "AddTask", "id": str(uuid4()), "title": f"Task {n}"},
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

    def test_repository_attachment_replay_replace_and_detach(self) -> None:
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
        add = {
            "kind": "SelectGithubRepository",
            "previous": None,
            "id": source["id"],
            "repository": source["key"],
        }
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=False):
            with self.assertRaises(ValidationError):
                apply_command(self.team.id, self.user, uuid4(), topic_id, add)
        topic.refresh_from_db()
        assert topic.conversation_id is not None
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=True):
            apply_command(self.team.id, self.user, uuid4(), topic_id, add)
        topic.refresh_from_db()
        assert topic.state["topic"]["context_sources"] == [source]
        assert topic.conversation_id is not None
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=True):
            apply_command(
                self.team.id,
                self.user,
                uuid4(),
                topic_id,
                {**add, "previous": str(uuid4()), "repository": "example/stale"},
            )
            topic.refresh_from_db()
            assert topic.state["topic"]["context_sources"] == [source]
            second = {**add, "id": str(uuid4()), "repository": "example/third"}
            apply_command(self.team.id, self.user, uuid4(), topic_id, second)
            apply_command(
                self.team.id,
                self.user,
                uuid4(),
                topic_id,
                {**second, "id": str(uuid4()), "repository": "Example/Third"},
            )
        topic.refresh_from_db()
        assert [s["key"] for s in topic.state["topic"]["context_sources"]] == ["example/second", "example/third"]
        apply_command(
            self.team.id, self.user, uuid4(), topic_id, {"kind": "RemoveContextSource", "source": source["id"]}
        )
        topic.refresh_from_db()
        assert [s["key"] for s in topic.state["topic"]["context_sources"]] == ["example/third"]

    def test_mission_repository_requires_owner_approval(self) -> None:
        topic_id = uuid4()
        create = api.create_and_run_task
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch(
                "products.hogs.backend.chat.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ),
        ):
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {"kind": "CreateTopic", "name": "Source review", "mission": "Review https://github.com/example/atlas"},
            )
        turn = ChatTurn.objects.get(topic_id=topic_id)
        complete_task_run(
            team_id=self.team.pk,
            run_id=turn.run_id,
            output={"reply": "Keep this source handy.", "suggested_repository": "example/atlas"},
        )
        finish_turn(turn.run_id, self.team.pk)
        topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
        assert not topic.state["topic"]["context_sources"]
        thread = topic.state["threads"][0]
        proposed = thread["state"]["NeedsYou"]["suggestions"][0]
        assert proposed == {"LinkRepository": {"repository": "example/atlas", "previous": None}}
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=True):
            apply_command(
                self.team.pk,
                self.user,
                uuid4(),
                topic_id,
                {
                    "kind": "Answer",
                    "thread": thread["id"],
                    "expected_review": thread.get("review_version", 0),
                    "task_id": str(uuid4()),
                    "suggestion": proposed,
                },
            )
        topic.refresh_from_db()
        assert [w["key"] for w in topic.state["topic"]["context_sources"]] == ["example/atlas"]

    def test_custom_view_endpoints_are_unavailable(self) -> None:
        view_id = uuid4()
        endpoints = [
            ("GET", ""),
            ("GET", "models/"),
            ("POST", "commands/"),
            ("POST", f"{view_id}/sources/"),
            ("PUT", f"{view_id}/files/sample.txt/"),
        ]
        for method, suffix in endpoints:
            url = f"/api/projects/{self.team.pk}/hogs/v1/views/{suffix}"
            with self.subTest(method=method, url=url):
                response = self.client.generic(method, url)
                assert response.status_code == 404, response.content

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
        turn = ChatTurn.objects.get(topic_id=topic)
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
        assert signal.call_args.kwargs["content"] == "Only paid plans"
        assert signal.call_args.kwargs["steer"] is True
        complete_task_run(team_id=self.team.pk, run_id=turn.run_id, output={"reply": "Activation increased."})
        finish_turn(turn.run_id, self.team.pk)
        finish_turn(turn.run_id, self.team.pk)
        state = self.client.get(url + "topics/" + topic + "/").json()
        threads = {thread["id"]: thread for thread in state["state"]["threads"]}
        assert threads[message]["state"] == "Handled"
        assert threads[message]["outcomes"] == []
        assert threads[steer_message]["outcomes"] == [
            {"Reply": {"to": "User", "text": "Activation increased.", "at": ANY, "run": str(turn.run_id)}}
        ]
        assert not ChatTurn.objects.filter(topic_id=topic, finished_at=None).exists()

    @parameterized.expand([("accepted", 200), ("unavailable", 400)])
    def test_stop_closes_a_queued_chat_run_at_once(self, outcome: str, status: int) -> None:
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
        with patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=(outcome, None)):
            stopped = self.client.post(url + f"topics/{topic}/threads/{message}/stop/")
        assert stopped.status_code == status, stopped.content
        snapshot = self.client.get(url + f"topics/{topic}/").json()
        thread = next(thread for thread in snapshot["state"]["threads"] if thread["id"] == message)
        if outcome == "accepted":
            assert snapshot["live"] == {"threads": [], "tasks": []}
            assert (thread["state"], thread["outcomes"]) == (
                "Handled",
                [{"Reply": {"to": "User", "text": "Stopped.", "at": ANY, "run": ANY}}],
            )
        else:
            assert stopped.json()["detail"] == "Could not stop this run. Try again."
            assert snapshot["live"]["threads"] == [message]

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
        assert topic.state["threads"][-1]["key"] == "file-review/3/notes/readme.txt"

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

        def send(command: dict) -> dict:
            batch = {"commands": [{"id": str(uuid4()), "topic": topic, "command": command}]}
            response = self.client.post(url + "commands/", batch, format="json")
            assert response.status_code == 200, response.content
            assert response.json()["results"][0]["status"] == "applied", response.content
            return response.json()

        send({"kind": "CreateTopicWithoutSort", "name": "Board", "mission": "Investigate trends"})
        send({"kind": "AddConfiguredTask", "id": item, "title": "Explain activation", "start": False})
        assert not BoardRun.objects.filter(topic_id=topic).exists()
        create = api.create_and_run_task
        with (
            patch("products.hogs.backend.board.check_access"),
            patch(
                "products.hogs.backend.board.api.create_and_run_task",
                side_effect=lambda **kwargs: create(**kwargs, start_workflow=False),
            ),
        ):
            send({"kind": "StartTask", "task": item})
        job = BoardRun.objects.get(topic_id=topic, item_id=item)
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
        followup = BoardRun.objects.exclude(pk=job.pk).get(topic_id=topic, item_id=item)
        assert followup.task_id == job.task_id
        assert self.run_details(followup.run_id).state["pending_user_message"] == "Which week?"
        with (
            patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)),
            self.captureOnCommitCallbacks(execute=True),
        ):
            send({"kind": "CancelRun", "task": item})
        complete_task_run(team_id=self.team.pk, run_id=followup.run_id, output={"reply": "Late answer."})
        finish_board(followup.run_id, self.team.pk)
        row = self.client.get(url + f"topics/{topic}/").json()["state"]["tasks"][0]
        assert (row["column"], row["result"]) == ("NeedsYou", "Run cancelled by person.")
        stopped = self.client.get(conversation_url).json()["attempts"][-1]
        assert (stopped["status"], stopped["reply"]) == ("cancelled", None)
        with patch("products.hogs.backend.board.check_access"):
            send({"kind": "SendBack", "task": item, "expected_review": row["review_version"], "note": "Use May."})
        retry = BoardRun.objects.filter(topic_id=topic, item_id=item).latest("id")
        assert retry.pk != followup.pk
        assert self.run_details(retry.run_id).state["pending_user_message"] == "Use May."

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
                {
                    "kind": "Chat",
                    "message_id": str(message_id),
                    "task_id": str(uuid4()),
                    "text": "Investigate the chart.",
                },
            )
            topic = Topic.objects.for_team(self.team.pk).get(pk=topic_id)
            parent = topic.turns.get()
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
            assert topic.turns.count() == 1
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
            args = {
                "team": self.team,
                "user": self.user,
                "parent_task_id": topic.conversation_id,
                "parent_run_id": answer_turn.run_id,
                "topic_id": topic_id,
                "item_id": UUID(child["item_id"]),
                "request_id": uuid4(),
                "question_run_id": UUID(child["run_id"]),
                "answer": "Last week",
            }
            with self.assertRaisesMessage(ValidationError, "no longer waiting"):
                answer_child(**{**args, "question_run_id": uuid4()})
            result = answer_child(**args)
            assert answer_child(**args) == result
            assert result["task_id"] == child["task_id"]
            assert self.run_details(result["run_id"]).state["pending_user_message"] == "Last week"
            complete_task_run(team_id=self.team.pk, run_id=answer_turn.run_id, output={"reply": "Following up."})
            complete_task_run(
                team_id=self.team.pk,
                run_id=result["run_id"],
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
            assert topic.state["threads"][0]["outcomes"][-1] == {
                "Reply": {"to": "User", "text": "Both weeks use the same dates.", "at": ANY, "run": str(resumed.run_id)}
            }
            assert next(item for item in topic.state["tasks"] if item["id"] == child["item_id"])["column"] == "Done"
