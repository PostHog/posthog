from uuid import uuid4

from unittest.mock import patch

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from products.hogs.backend.models import Topic
from products.hogs.backend.replication import apply_command
from products.product_analytics.backend.facade.models import Insight

from . import conftest


class TestTopicReplica(conftest.TopicsTestCase):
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
        assert page.keys() == {"topics", "cursor", "more", "live_scouts"}
        assert page["topics"][0].keys() == {"revision", "state", "live", "first_unseen"}
        assert page["topics"][0]["state"].keys() == {
            "permissions",
            "open_requests",
            "topic",
            "goal_findings",
            "goal_proposals",
            "goal_scout_runs",
            "pending_goal_research",
            "archived",
            "deleted",
            "archived_threads",
            "deleted_files",
            "removed_facts",
            "removed_rules",
            "threads",
            "tasks",
            "activity",
            "history",
        }
        assert page["topics"][0]["revision"] == 2
        assert page["topics"][0]["state"]["tasks"][0]["id"] == task
        assert self.client.get(url + "changes/", {"cursor": page["cursor"]}).json()["topics"] == []

        rows = {row["key"]: row for group in page["topics"][0]["state"]["permissions"] for row in group["rows"]}
        assert rows["start-follow-up"] == {
            "key": "start-follow-up",
            "label": "Start follow-up tasks",
            "value": "Ask",
            "effective_value": "Ask",
            "default": "Ask",
            "note": "Follow-ups requested in chat can start immediately.",
        }
        self._send(topic, {"kind": "SetPermission", "key": "posthog-access:feature_flags", "value": "Deny"})
        self._send(topic, {"kind": "SetPermission", "key": "posthog-access:annotations", "value": "Allow"})
        self._send(
            topic,
            {"kind": "SetPermission", "key": "github-other-repositories", "value": "Deny", "detail": ["demo/app"]},
        )
        self._send(topic, {"kind": "SetPostHogChanges", "posthog_changes": "allow_all"})
        [updated] = self.client.get(url + "changes/", {"cursor": page["cursor"]}).json()["topics"]
        rows = {row["key"]: row for group in updated["state"]["permissions"] for row in group["rows"]}
        assert {
            key: (rows[key]["value"], rows[key]["effective_value"])
            for key in ("posthog-access:surveys", "posthog-access:annotations", "posthog-access:feature_flags")
        } == {
            "posthog-access:surveys": ("Ask", "Allow"),
            "posthog-access:annotations": ("Allow", "Allow"),
            "posthog-access:feature_flags": ("Deny", "Deny"),
        }
        assert {key: row["detail"] for key, row in rows.items() if "detail" in row} == {
            "github-other-repositories": ["demo/app"]
        }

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
