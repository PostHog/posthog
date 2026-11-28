import json
from typing import Any

from unittest.mock import patch

from parameterized import parameterized
from rest_framework import status

from posthog.storage import object_storage

from products.posthog_ai.backend.message_routing import SandboxSession
from products.posthog_ai.backend.models.assistant import Conversation
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.logic.services.living_artifacts import _find_source_artifact
from products.tasks.backend.logic.services.task_analysis import create_task_analysis
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.tests.test_api import BaseTaskAPITest

REMOVED = "zorblax"
KEPT = "kestrel"


def _user_line(text: str, *, entities: list[dict[str, Any]] | None = None) -> str:
    params: dict[str, Any] = {"content": text}
    if entities is not None:
        params["_meta"] = {"attached_context": entities}
    return json.dumps({"notification": {"method": "_posthog/user_message", "params": params}})


def _agent_line(text: str) -> str:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    return json.dumps({"notification": {"method": "session/update", "params": {"update": update}}})


def _output_artifact(task: Task, run: TaskRun, name: str) -> dict[str, Any]:
    return {
        "id": f"art-{name}",
        "name": name,
        "type": "output",
        "source": "agent_output",
        "content_type": "image/png",
        "storage_path": f"tasks/artifacts/team_{task.team_id}/task_{task.id}/run_{run.id}/{name}",
        "uploaded_at": "2026-01-01T00:00:00+00:00",
    }


class TestConversationHistoryReaders(BaseTaskAPITest):
    def _chain(self, *, cut: bool) -> tuple[Task, TaskRun]:
        task = self.create_task()
        first = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"attached_context": [{"type": "dashboard", "id": f"{KEPT}-1"}]},
        )
        second = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"resume_from_run_id": str(first.id), "analytics_query_context": [{"query": f"{KEPT} query"}]},
        )
        second.artifacts = [_output_artifact(task, second, f"{KEPT}.png")]
        second.save(update_fields=["artifacts"])
        third = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={
                "resume_from_run_id": str(second.id),
                "attached_context": [{"type": "dashboard", "id": f"{REMOVED}-1"}],
                "analytics_query_context": [{"query": f"{REMOVED} query"}],
            },
        )
        third.artifacts = [_output_artifact(task, third, f"{REMOVED}.png")]
        third.save(update_fields=["artifacts"])
        edited_state: dict[str, Any] = {"resume_from_run_id": str(third.id)}
        if cut:
            edited_state["edit_cut"] = {"run_id": str(second.id), "index": 2}
        edited = TaskRun.objects.create(task=task, team=self.team, status=TaskRun.Status.COMPLETED, state=edited_state)
        follow_up = TaskRun.objects.create(
            task=task,
            team=self.team,
            status=TaskRun.Status.COMPLETED,
            state={"resume_from_run_id": str(edited.id), "stream_thin_tail": True},
        )
        logs = {
            first: [_user_line(f"one {KEPT}"), _agent_line("reply one")],
            second: [
                _user_line("two", entities=[{"type": "insight", "id": f"{KEPT}-2"}]),
                _agent_line("reply two"),
                _user_line(f"three {REMOVED}", entities=[{"type": "insight", "id": f"{REMOVED}-2"}]),
                _agent_line(f"reply about {REMOVED}"),
            ],
            third: [_user_line(f"four {REMOVED}", entities=[{"type": "insight", "id": f"{REMOVED}-3"}])],
            edited: [_user_line("three again"), _agent_line("new reply")],
            follow_up: [_user_line("five")],
        }
        for run, lines in logs.items():
            object_storage.write(run.log_url, "".join(f"{line}\n" for line in lines).encode("utf-8"))
        return task, follow_up

    def _logs_endpoint(self, task: Task, run: TaskRun) -> str:
        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.content.decode("utf-8")

    def _session_logs(self, task: Task, run: TaskRun) -> str:
        response = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/session_logs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.content.decode("utf-8")

    def _history(self, task: Task, run: TaskRun) -> str:
        entries = tasks_facade.read_task_run_history(run.id, task.id, self.team.id, max_bytes=1_000_000)
        return json.dumps(entries)

    def _stream_backlog_events(self, task: Task, run: TaskRun) -> list[dict[str, Any]]:
        response: Any = self.client.get(f"/api/projects/@current/tasks/{task.id}/runs/{run.id}/stream/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        content = b"".join(response.streaming_content).decode("utf-8")
        events = []
        for block in (part for part in content.split("\n\n") if part.strip()):
            fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
            if fields.get("id", "").startswith("log-"):
                events.append({"id": fields["id"], "data": json.loads(fields["data"])})
        return events

    def _stream_backlog(self, task: Task, run: TaskRun) -> str:
        return json.dumps(self._stream_backlog_events(task, run))

    def _task_analysis(self, task: Task, run: TaskRun) -> str:
        with (
            patch("products.tasks.backend.logic.services.task_analysis.tag_task_artifact"),
            patch("products.tasks.backend.logic.services.workflow_dispatch.enqueue_or_start_workflow"),
        ):
            analysis_task, _created = create_task_analysis(
                team=self.team, user_id=self.user.id, target_task=task, target_run=run
            )
        analysis_run = analysis_task.latest_run
        assert analysis_run is not None
        artifact = object_storage.read(analysis_run.artifacts[0]["storage_path"]) or ""
        return artifact + json.dumps(analysis_run.state.get("analytics_query_context"))

    def _artifact_lookups(self, task: Task, run: TaskRun) -> str:
        found = []
        for artifact in (entry for chain_run in run.get_resume_chain() for entry in chain_run.artifacts or []):
            path = artifact["storage_path"]
            found.append(run.find_artifact_in_resume_chain(path))
            found.append(_find_source_artifact(run, source_artifact_id=None, source_storage_path=path))
            found.append(_find_source_artifact(run, source_artifact_id=artifact["id"], source_storage_path=None))
        return json.dumps(found)

    def _seen_entities(self, task: Task, run: TaskRun) -> str:
        conversation = Conversation.objects.create(
            user=self.user, team=self.team, agent_runtime=Conversation.AgentRuntime.SANDBOX
        )
        return json.dumps(SandboxSession(conversation, self.user)._collect_seen_entity_refs(run))

    @parameterized.expand(
        [
            (reader, cut)
            for reader in (
                "_logs_endpoint",
                "_session_logs",
                "_history",
                "_stream_backlog",
                "_task_analysis",
                "_artifact_lookups",
                "_seen_entities",
            )
            for cut in (True, False)
        ]
    )
    def test_reader_leaves_out_what_an_edit_removed(self, reader: str, cut: bool) -> None:
        task, run = self._chain(cut=cut)

        seen = getattr(self, reader)(task, run)

        self.assertIn(KEPT, seen)
        self.assertEqual(REMOVED in seen, not cut)

    def test_stream_backlog_ids_are_the_logs_endpoint_indexes(self) -> None:
        task, run = self._chain(cut=True)

        logged = [json.loads(line) for line in self._logs_endpoint(task, run).splitlines()]
        backlog = self._stream_backlog_events(task, run)

        self.assertEqual(
            [(event["id"], event["data"]) for event in backlog],
            [(f"log-{index}", entry) for index, entry in enumerate(logged)],
        )

    def test_without_a_cut_the_history_is_the_raw_resume_chain(self) -> None:
        task, run = self._chain(cut=False)

        log_urls = tasks_facade.get_task_run_log_urls(run.id, task.id, self.team.id)
        assert log_urls is not None
        raw = tasks_facade.read_task_run_log_content(log_urls)

        self.assertEqual(tasks_facade.read_task_run_logs(run.id, task.id, self.team.id), raw)
        self.assertEqual(self._logs_endpoint(task, run), raw)
