import json
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.core.cache import cache
from django.utils import timezone

from rest_framework.test import APIClient

from posthog.models.oauth import OAuthAccessToken, OAuthApplication
from posthog.temporal.oauth import ARRAY_APP_CLIENT_ID_DEV

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.hogs.backend.models import BoardRun, ChatTurn, ChildWait, Topic
from products.hogs.backend.routine_results import publish_step_result
from products.hogs.backend.scouts import _open_reports
from products.hogs.backend.task_profiles import HOGS, HOGS_MCP_SCOPES
from products.product_analytics.backend.facade.models import Insight
from products.signals.backend.facade import api as signals
from products.signals.backend.facade.testing import create_source_scout, file_scout_report
from products.tasks.backend.facade import api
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
            profile=HOGS,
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
        ChatTurn.objects.create(
            topic=self.topic, run_id=self.task_run.id, message_id=uuid4(), text="Keep watching activation"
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
        job = BoardRun.objects.get(run_id=response.json()["run_id"])
        child = api.get_task_run(job.run_id, self.team.pk)
        assert child is not None
        assert child.state["agent_parent_task_id"] == str(self.task_id)
        assert child.state["agent_parent_run_id"] == str(self.task_run.id)
        assert "hogs_task:write" not in create_child.call_args.kwargs["options"].mcp_scopes

        old_turn = ChatTurn.objects.get(run_id=self.task_run.id)
        old_turn.finished_at = timezone.now()
        old_turn.save(update_fields=["finished_at"])
        ChatTurn.objects.create(topic=self.topic, run_id=uuid4(), message_id=uuid4(), text="A new turn")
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

    def test_follow_up_rule_holds_or_blocks_tasks_the_agent_starts(self):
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
            assert not ChildWait.objects.filter(topic=self.topic).exists()
            assert create_child.call_count == 0
            assert (task(item_id)["column"], task(item_id)["result"]) == (
                "NeedsYou",
                "A rule asks you to approve new tasks.",
            )

            person({"kind": "Approve", "task": item_id, "expected_review": 0, "always": False, "rule_id": str(uuid4())})
            job = BoardRun.objects.get(topic=self.topic, item_id=item_id)
            assert (job.parent_turn.run_id, str(job.request_id)) == (self.task_run.id, body["request_id"])
            child = api.get_task_run(job.run_id, self.team.pk)
            assert child is not None
            assert child.state["agent_parent_run_id"] == str(self.task_run.id)
            assert task(item_id)["column"] == "InProgress"
            started = self.agent.post(self.url + "tasks/start/", body, format="json").json()
            assert (started["status"], started["run_id"]) == ("started", str(job.run_id))

            person(rule("Deny", "Never start new tasks"))
            blocked = self.agent.post(self.url + "tasks/start/", {**body, "request_id": str(uuid4())}, format="json")
            assert blocked.status_code == 400
            assert blocked.json()["detail"] == (
                "The rule “Never start new tasks” blocks new tasks in this Hog, so no task was created."
            )
            self.topic.refresh_from_db()
            assert [t["id"] for t in self.topic.state["tasks"]] == [item_id]

            own = str(uuid4())
            person({"kind": "AddConfiguredTask", "id": own, "title": "My own task"})
            assert task(own)["column"] == "InProgress"
            assert create_child.call_count == 2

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
                "reports": [
                    {
                        "id": uuid4(),
                        "title": "No data",
                        "summary": "Events stopped.",
                        "filed_at": "2026-11-26T09:00:00Z",
                    }
                ]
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
                    "text": "Weekly rage clicks under 200",
                    "insight_short_id": insight.short_id,
                },
            ),
            (
                "context/",
                {
                    "kind": "fact",
                    "text": "Events stopped on Nov 6",
                    "source_label": insight.name,
                    "source_url": f"http://127.0.0.1:8010/project/{self.team.pk}/insights/{insight.short_id}",
                },
            ),
            (
                "context/",
                {
                    "kind": "rule",
                    "text": "Ask before starting a follow-up",
                    "effect": "ask",
                    "action": "start-follow-up",
                },
            ),
            ("sources/", {"connection": "notion", "kind": "page", "key": "a1b2", "label": "Upload runbook"}),
            ("files/write/", {"request_id": "qa-note", "path": "notes/qa.md", "text": "QA file test\n"}),
        ]
        for path, body in bodies:
            for _ in range(2):
                response = self.agent.post(self.url + path, body, format="json")
                assert response.status_code == 200, response.content
        read = self.agent.get(self.url + "files/", {"path": "notes/qa.md"}).json()
        assert (read["text"], read["revision"], read["next_offset"]) == ("QA file test\n", 1, None)
        assert self.agent.get(self.url).json()["context"]["files"] == ["notes/qa.md"]
        self.topic.refresh_from_db()
        topic = self.topic.state["topic"]
        assert [g["text"] for g in topic["goals"]] == ["Weekly rage clicks under 200"]
        assert topic["goals"][0]["insight"] == {"short_id": insight.short_id, "name": insight.name}
        assert [f["text"] for f in topic["facts"]] == ["Events stopped on Nov 6"]
        assert topic["facts"][0]["provenance"]["source"] == {
            "label": insight.name,
            "url": f"/project/{self.team.pk}/insights/{insight.short_id}",
        }
        assert [r["text"] for r in topic["rules"]] == ["Ask before starting a follow-up"]
        assert [(w["connection"], w["kind"], w["key"], w["label"]) for w in topic["context_sources"]] == [
            ("notion", "page", "a1b2", "Upload runbook")
        ]

    def test_topic_lists_and_reads_files_its_board_tasks_saved(self):
        item_id, run_id = uuid4(), uuid4()
        task_id = uuid4()
        BoardRun.objects.create(topic=self.topic, item_id=item_id, task_id=task_id, run_id=run_id, finished=True)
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
        report_id = file_scout_report(
            team_id=self.team.pk,
            scout_id=result["id"],
            task_run_id=self.task_run.id,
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
