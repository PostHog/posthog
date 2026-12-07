from uuid import uuid4

from unittest.mock import patch

from django.utils import timezone

from products.hogs.backend.chat import finish_turn
from products.hogs.backend.models import ChatTurn, Topic
from products.hogs.backend.task_profiles import HOGS_CHAT
from products.hogs.backend.tasks import reconcile_topic_tasks
from products.tasks.backend.facade import api
from products.tasks.backend.facade.testing import complete_task_run

from . import conftest


class TestTopicFiles(conftest.TopicsTestCase):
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

        run_id = uuid4()
        ChatTurn.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=topic,
            message_id=uuid4(),
            run_id=run_id,
            text="Private chat",
            finished_at=timezone.now(),
        )
        report = api.create_and_run_task(
            team=self.team,
            user_id=self.user.pk,
            profile=HOGS_CHAT,
            title="Review a report",
            description="Review a report.",
            start_workflow=False,
        )
        assert report.latest_run
        active_run_id = report.latest_run.id
        ChatTurn.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            topic=topic,
            message_id=uuid4(),
            target_message_id=uuid4(),
            run_id=active_run_id,
            text="Private active chat",
        )
        with (
            patch(
                "products.tasks.backend.facade.cancellation.cancel_task_run", return_value=("accepted", None)
            ) as stop,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self._send(topic.pk, {"kind": "DeleteTopic"})
            assert topic.files.count() == 3
            assert topic.turns.get(run_id=run_id).text == "Private chat"
        assert not topic.files.exists()
        assert not topic.turns.exclude(text="").exists()
        assert topic.turns.filter(run_id=active_run_id, finished_at=None).exists()
        assert stop.call_args.args == (active_run_id, report.task_id, self.team.pk)
        complete_task_run(team_id=self.team.pk, run_id=active_run_id, output={"reply": "Late reply"})
        finish_turn(active_run_id, self.team.pk)
        reconcile_topic_tasks(self.team.pk, str(topic.pk))
        assert not topic.turns.exists()
        assert self.client.get(url).status_code == 404
        feed = self.client.get(f"/api/projects/{self.team.pk}/hogs/v1/changes/").json()
        [tombstone] = [row for row in feed["topics"] if row["state"]["topic"]["id"] == str(topic.pk)]
        assert tombstone["state"]["deleted"]
        assert tombstone["state"]["threads"] == []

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
