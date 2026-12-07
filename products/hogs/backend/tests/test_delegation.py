from types import SimpleNamespace
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.utils import timezone

from rest_framework.exceptions import PermissionDenied, ValidationError

from products.hogs.backend.delegation import reconcile_notification, reconcile_wait, spawn_child, wait_for_children
from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic
from products.hogs.backend.replication import apply_command


class TestDelegation(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.topic_id = uuid4()
        apply_command(
            self.team.pk,
            self.user,
            uuid4(),
            self.topic_id,
            {"kind": "CreateTopicWithoutSort", "name": "Research", "mission": "Investigate activation"},
        )
        self.topic = Topic.objects.for_team(self.team.pk).get(pk=self.topic_id)
        self.topic.conversation_id = uuid4()
        self.topic.save(update_fields=["conversation_id"])
        self.turn = ChatTurn.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, topic=self.topic, message_id=uuid4(), text="Investigate", run_id=uuid4()
        )

    def test_spawn_is_idempotent_and_links_the_originating_thread(self) -> None:
        self.topic.chat_model = "zai-org/glm-5.3-flash"
        self.topic.save(update_fields=["chat_model"])
        request = uuid4()
        task_id, run_id = uuid4(), uuid4()
        created = SimpleNamespace(task_id=task_id, latest_run=SimpleNamespace(id=run_id))
        with (
            patch("products.hogs.backend.board.check_access"),
            patch("products.hogs.backend.board.environment", return_value=uuid4()),
            patch("products.hogs.backend.board.api.create_and_run_task", return_value=created) as create,
        ):
            first = spawn_child(
                self.team,
                self.user,
                self.topic.conversation_id,
                self.turn.run_id,
                self.topic_id,
                request,
                "Review",
                "Investigate",
            )
            assert (
                spawn_child(
                    self.team,
                    self.user,
                    self.topic.conversation_id,
                    self.turn.run_id,
                    self.topic_id,
                    request,
                    "Review",
                    "Investigate",
                )
                == first
            )
        assert create.call_count == 1
        assert create.call_args.kwargs["extra_run_state"]["agent_parent_run_id"] == str(self.turn.run_id)
        assert {"question", "details"} <= create.call_args.kwargs["options"].output_schema["properties"].keys()
        assert create.call_args.kwargs["options"].model == self.topic.chat_model
        job = BoardRun.objects.for_team(self.team.pk).get(run_id=run_id)
        assert job.parent_turn == self.turn
        self.topic.refresh_from_db()
        assert self.topic.state["tasks"][0]["from_thread"] == str(self.turn.message_id)
        assert self.topic.state["tasks"][0].get("model") is None

    def test_spawn_clones_only_linked_repositories(self) -> None:
        source = {
            "id": str(uuid4()),
            "key": "Example/App",
            "label": "Example/App",
            "connection": "github",
            "kind": "repository",
        }
        with patch("products.hogs.backend.replication.personal_repository_available", return_value=True):
            apply_command(
                self.team.pk, self.user, uuid4(), self.topic_id, {"kind": "AddContextSource", "source": source}
            )
        created = SimpleNamespace(task_id=uuid4(), latest_run=SimpleNamespace(id=uuid4()))
        with (
            patch("products.hogs.backend.board.check_access"),
            patch("products.hogs.backend.board.environment", return_value=uuid4()),
            patch("products.hogs.backend.board.api.personal_repository_available", return_value=True),
            patch("products.hogs.backend.board.api.create_and_run_task", return_value=created) as create,
        ):
            with self.assertRaisesMessage(ValidationError, "Link example/other"):
                spawn_child(
                    self.team,
                    self.user,
                    self.topic.conversation_id,
                    self.turn.run_id,
                    self.topic_id,
                    uuid4(),
                    "Review",
                    "Read the code",
                    clone=("example/other",),
                )
            spawn_child(
                self.team,
                self.user,
                self.topic.conversation_id,
                self.turn.run_id,
                self.topic_id,
                uuid4(),
                "Review",
                "Read the code",
                clone=("example/app",),
            )
        assert create.call_args.kwargs["repositories"] == ["Example/App"]

    def test_child_task_cannot_delegate(self) -> None:
        with self.assertRaises(PermissionDenied):
            spawn_child(
                self.team, self.user, uuid4(), self.turn.run_id, self.topic_id, uuid4(), "Review", "Investigate"
            )

    def test_delegation_limits_running_children(self) -> None:
        for _ in range(3):
            BoardRun.objects.for_team(self.team.pk).create(
                team_id=self.team.pk,
                topic=self.topic,
                item_id=uuid4(),
                task_id=uuid4(),
                run_id=uuid4(),
                parent_turn=self.turn,
            )
        with self.assertRaises(ValidationError):
            spawn_child(
                self.team,
                self.user,
                self.topic.conversation_id,
                self.turn.run_id,
                self.topic_id,
                uuid4(),
                "Review",
                "Investigate",
            )

    def test_wait_releases_on_failure_and_leaves_other_children_for_notification(self) -> None:
        first = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
            finished=True,
        )
        second = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
        )
        result = wait_for_children(
            self.team,
            self.user,
            self.topic.conversation_id,
            self.turn.run_id,
            self.topic_id,
            uuid4(),
            [first.item_id, second.item_id],
        )
        assert result["status"] == "waiting"
        wait = ChildWait.objects.for_team(self.team.pk).get(topic=self.topic)
        self.turn.finished_at = timezone.now()
        self.turn.save(update_fields=["finished_at"])
        runs = {
            self.turn.run_id: SimpleNamespace(is_terminal=True, status="completed"),
            first.run_id: SimpleNamespace(
                is_terminal=True, status="failed", output={}, error_message="Failed", id=first.run_id, state={}
            ),
            second.run_id: SimpleNamespace(is_terminal=False),
        }
        new_run = uuid4()
        changes_url = f"/api/projects/{self.team.pk}/hogs/v1/changes/"
        with (
            patch(
                "products.hogs.backend.delegation.api.get_task_run", side_effect=lambda run_id, team_id: runs[run_id]
            ),
            patch("products.hogs.backend.delegation.api.run_task", return_value=SimpleNamespace(run_id=new_run)),
            patch("products.hogs.backend.chat.check_access"),
            patch(
                "products.hogs.backend.service.get_task_run_completed_at",
                side_effect=lambda run_ids, team_id: dict.fromkeys(run_ids),
            ),
        ):
            cursor = self.client.get(changes_url).json()["cursor"]
            reconcile_wait(self.team.pk, wait.pk)
            [changed] = self.client.get(changes_url, {"cursor": cursor}).json()["topics"]
        wait.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        assert wait.status == "resumed"
        assert first.notified and not second.notified
        assert ChatTurn.objects.for_team(self.team.pk).get(run_id=new_run).target_message_id == self.turn.message_id
        assert changed["live"]["threads"] == [str(self.turn.message_id)]

    def test_child_stopped_by_the_person_does_not_resume_the_parent(self) -> None:
        item = uuid4()
        apply_command(
            self.team.pk,
            self.user,
            uuid4(),
            self.topic_id,
            {"kind": "AddConfiguredTask", "id": str(item), "title": "Review", "start": False},
        )
        apply_command(
            self.team.pk,
            self.user,
            uuid4(),
            self.topic_id,
            {"kind": "MoveTask", "task": str(item), "column": "InProgress"},
        )
        job = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk, topic=self.topic, item_id=item, task_id=uuid4(), run_id=uuid4(), parent_turn=self.turn
        )
        wait_for_children(
            self.team, self.user, self.topic.conversation_id, self.turn.run_id, self.topic_id, uuid4(), [item]
        )
        wait = ChildWait.objects.for_team(self.team.pk).get(topic=self.topic)
        self.turn.finished_at = timezone.now()
        self.turn.save(update_fields=["finished_at"])
        with (
            patch("products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)),
            self.captureOnCommitCallbacks(execute=True),
        ):
            url = f"/api/projects/{self.team.pk}/hogs/v1"
            stopped = self.client.post(f"{url}/topics/{self.topic_id}/threads/{self.turn.message_id}/stop/")
        assert stopped.status_code == 200
        job.refresh_from_db()
        assert job.finished
        runs = {
            self.turn.run_id: SimpleNamespace(is_terminal=True, status="completed"),
            job.run_id: SimpleNamespace(is_terminal=False),
        }
        with (
            patch(
                "products.hogs.backend.delegation.api.get_task_run", side_effect=lambda run_id, team_id: runs[run_id]
            ),
            patch("products.hogs.backend.delegation.api.run_task") as resume,
            patch("products.hogs.backend.chat.check_access"),
        ):
            reconcile_wait(self.team.pk, wait.pk)
            reconcile_notification(self.team.pk, job.pk)
        wait.refresh_from_db()
        assert wait.status == "cancelled"
        assert not resume.called
        assert ChatTurn.objects.for_team(self.team.pk).filter(topic=self.topic).count() == 1
        sibling = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
            finished=True,
        )
        runs[sibling.run_id] = SimpleNamespace(
            is_terminal=True, status="completed", output={}, error_message=None, id=sibling.run_id, state={}
        )
        with (
            patch(
                "products.hogs.backend.delegation.api.get_task_run", side_effect=lambda run_id, team_id: runs[run_id]
            ),
            patch(
                "products.hogs.backend.delegation.api.run_task", return_value=SimpleNamespace(run_id=uuid4())
            ) as resume,
            patch("products.hogs.backend.chat.check_access"),
        ):
            reconcile_notification(self.team.pk, sibling.pk)
        assert (
            "Task “Review”"
            in resume.call_args.kwargs["validated_data"]["pending_user_message"].split(
                "Other tasks from this request:"
            )[1]
        )
        assert "was stopped by the person." in resume.call_args.kwargs["validated_data"]["pending_user_message"]

        self.topic.turns.filter(finished_at=None).update(finished_at=timezone.now())
        text = "What happened with the work?"
        command = {"kind": "Chat", "text": text, "message_id": str(uuid4()), "task_id": str(uuid4())}
        with (
            patch("products.hogs.backend.chat.check_access"),
            patch(
                "products.hogs.backend.chat.api.run_task", return_value=SimpleNamespace(run_id=uuid4())
            ) as start_next,
        ):
            result = self.client.post(
                f"{url}/commands/",
                {"commands": [{"id": str(uuid4()), "topic": str(self.topic_id), "command": command}]},
                format="json",
            )
        assert result.json()["results"][0]["status"] == "applied"
        assert start_next.call_count == 1
        assert (
            "The person stopped these child tasks:\n- Review"
            in start_next.call_args.kwargs["validated_data"]["pending_user_message"]
        )
        assert self.topic.turns.last().text == text

    def test_automatic_notification_waits_for_active_user_turn(self) -> None:
        job = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
            finished=True,
        )
        run = SimpleNamespace(
            is_terminal=True,
            status="completed",
            output={"reply": "Done", "needs_input": False},
            error_message=None,
            id=job.run_id,
        )
        with (
            patch("products.hogs.backend.delegation.api.get_task_run", return_value=run),
            patch(
                "products.hogs.backend.delegation.api.run_task", return_value=SimpleNamespace(run_id=uuid4())
            ) as resume,
            patch("products.hogs.backend.chat.check_access"),
        ):
            reconcile_notification(self.team.pk, job.pk)
            assert not resume.called
            self.turn.finished_at = timezone.now()
            self.turn.save(update_fields=["finished_at"])
            reconcile_notification(self.team.pk, job.pk)
        job.refresh_from_db()
        assert job.notified
        assert resume.call_count == 1

    def test_question_wakes_parent_without_waiting_for_other_children(self) -> None:
        question = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
            finished=True,
        )
        pending = BoardRun.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=self.topic,
            item_id=uuid4(),
            task_id=uuid4(),
            run_id=uuid4(),
            parent_turn=self.turn,
        )
        wait_for_children(
            self.team,
            self.user,
            self.topic.conversation_id,
            self.turn.run_id,
            self.topic_id,
            uuid4(),
            [question.item_id, pending.item_id],
        )
        wait = ChildWait.objects.for_team(self.team.pk).get(topic=self.topic)
        self.turn.finished_at = timezone.now()
        self.turn.save(update_fields=["finished_at"])
        runs = {
            self.turn.run_id: SimpleNamespace(is_terminal=True, status="completed"),
            question.run_id: SimpleNamespace(
                is_terminal=True,
                status="completed",
                output={"reply": "Which segment?", "needs_input": True},
                error_message=None,
                id=question.run_id,
            ),
            pending.run_id: SimpleNamespace(is_terminal=False),
        }
        with (
            patch(
                "products.hogs.backend.delegation.api.get_task_run", side_effect=lambda run_id, team_id: runs[run_id]
            ),
            patch(
                "products.hogs.backend.delegation.api.run_task", return_value=SimpleNamespace(run_id=uuid4())
            ) as resume,
            patch("products.hogs.backend.chat.check_access"),
        ):
            reconcile_wait(self.team.pk, wait.pk)
        message = resume.call_args.kwargs["validated_data"]["pending_user_message"]
        assert str(question.item_id) in message
        assert str(question.run_id) in message
        assert "Which segment?" in message
