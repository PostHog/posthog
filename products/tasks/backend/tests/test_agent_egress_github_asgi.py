import os
import re
import json
import asyncio
import hashlib
import importlib
from datetime import timedelta
from uuid import uuid4

from posthog.test.base import NonAtomicBaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from aioresponses import CallbackResult, aioresponses
from asgiref.sync import async_to_sync, sync_to_async
from asgiref.testing import ApplicationCommunicator
from parameterized import parameterized
from yarl import URL

from posthog.integrations import IntegrationManager
from posthog.models import OrganizationMembership

from products.access_control.backend.models import AccessControl
from products.security.backend.tests.helpers import seed_rules
from products.tasks.backend.logic.services.agent_egress import AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadCredential,
    GitHubReadOperation,
)
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.presentation.agent_egress_github_ingress import GitHubReadASGI
from products.tasks.backend.presentation.views.agent_egress_github import AGENT_EGRESS_GITHUB_PURPOSE

PATH = "/api/projects/1/internal/agent_egress/runs/00000000-0000-0000-0000-000000000001/executions/00000000-0000-0000-0000-000000000002/github_read/"


class TestGitHubReadASGIAuthority(NonAtomicBaseTest):
    CLASS_DATA_LEVEL_SETUP = False

    @parameterized.expand([(False, 200), (True, 404)])
    @override_settings(
        AGENT_EGRESS_REGION="test-us", AGENT_EGRESS_GITHUB_JWT_SECRETS=["synthetic-executor-key-0000000000"]
    )
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_access_withdrawn_during_upstream_read_is_not_cached(self, withdrawn: bool, status: int) -> None:
        seed_rules()
        OrganizationMembership.objects.filter(organization=self.organization, user=self.user).update(level=1)
        integration = IntegrationManager.github.oauth.create(self.team.id, external_id="12345", config={})
        task = Task.objects.create(team=self.team, created_by=self.user, title="Read pull requests")
        run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            github_api_read_access={
                "repositories": [
                    {
                        "repository": "example/repo",
                        "repository_id": 1,
                        "operations": [GitHubReadOperation.PULL_REQUEST_LIST],
                    }
                ]
            },
            state={
                "sandbox_id": "sb-api",
                "sandbox_backend": "modal",
                "github_read_access": True,
                "agent_egress_git_reads": True,
            },
        )
        execution_id = uuid4()
        AgentEgressRegistry(region="test-us").register(
            team_id=self.team.id,
            run_id=run.id,
            execution_id=execution_id,
            actor_id=self.user.id,
            authority="run-a.egress.example.com",
            relay_key_sha256="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            sandbox_id="sb-api",
        )
        AgentEgressGitHubGrants(region="test-us").publish(
            team_id=self.team.id,
            run_id=run.id,
            execution_id=execution_id,
            integration_ref=integration.reference,
            installation_id=12345,
            credentials=(
                GitHubApiReadCredential(
                    repository="example/repo",
                    repository_id=1,
                    integration_ref=integration.reference,
                    installation_id=12345,
                    operations=(GitHubReadOperation.PULL_REQUEST_LIST,),
                    token="synthetic-upstream-token",
                    expires_at=timezone.now() + timedelta(minutes=10),
                ),
            ),
            version=uuid4(),
            previous_version=None,
        )
        rule = AccessControl.objects.create(
            team=self.team, resource="integration", resource_id=str(integration.id), access_level="viewer"
        )

        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if withdrawn:
                AccessControl.objects.filter(id=rule.id).update(access_level="none")
            return CallbackResult(status=200, body="[]")

        with patch("django.setup"), patch.dict(os.environ):
            module = importlib.import_module("products.tasks.backend.agent_egress_github_asgi")
        app = GitHubReadASGI(module._GitHubHandler())
        body = json.dumps({"operation": "pull_request_list", "repository": "example/repo"}).encode()
        token = AGENT_EGRESS_GITHUB_PURPOSE.mint(
            {
                "team_id": self.team.id,
                "sub": str(run.id),
                "execution_id": str(execution_id),
                "region": "test-us",
                "operation": "pull_request_list",
                "repository": "example/repo",
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "iat": int(timezone.now().timestamp()),
            }
        )

        async def send():
            comm = ApplicationCommunicator(
                app,
                {
                    "type": "http",
                    "http_version": "1.1",
                    "method": "POST",
                    "scheme": "https",
                    "path": f"/api/projects/{self.team.id}/internal/agent_egress/runs/{run.id}/executions/{execution_id}/github_read/",
                    "query_string": b"",
                    "client": ("127.0.0.1", 1234),
                    "server": ("testserver", 443),
                    "headers": [
                        (b"host", b"testserver"),
                        (b"content-type", b"application/json"),
                        (b"authorization", f"Bearer {token}".encode()),
                    ],
                },
            )
            await comm.send_input({"type": "http.request", "body": body})
            start = await comm.receive_output(timeout=10)
            response_body = b""
            while True:
                chunk = await comm.receive_output(timeout=10)
                response_body += chunk.get("body", b"")
                if not chunk.get("more_body", False):
                    break
            await comm.wait()
            return start["status"], json.loads(response_body)

        with aioresponses() as upstream_http:
            upstream_http.get(
                re.compile(r"https://api\.github\.com/repos/example/repo/pulls(?:\?.*)?$"),
                callback=sync_to_async(upstream),
            )
            response_status, result = async_to_sync(send)()
            self.assertEqual(sum(len(calls) for calls in upstream_http.requests.values()), 1)
        self.assertEqual(response_status, status, result)
        if withdrawn:
            self.assertEqual(result["detail"], "github_grant_changed")
            self.assertNotIn("items", result)
        else:
            self.assertEqual(result["items"], [])


class TestGitHubReadASGI(SimpleTestCase):
    def communicator(self, app, **scope):
        return ApplicationCommunicator(
            app,
            {"type": "http", "client": ("127.0.0.1", 1234), "method": "POST", "path": PATH, **scope},
        )

    async def test_untrusted_or_noncanonical_requests_never_reach_django(self):
        async def handler(*args):
            self.fail("Rejected request reached Django")

        app = GitHubReadASGI(handler)
        for scope, status in (
            ({"client": ("10.1.1.1", 1234)}, 403),
            ({"path": PATH.replace("projects", "environments")}, 404),
            ({"path": PATH + "extra"}, 404),
            ({"method": "GET"}, 404),
        ):
            comm = self.communicator(app, **scope)
            self.assertEqual((await comm.receive_output())["status"], status)
            await comm.wait()

    async def test_chunked_upload_is_bounded_before_django(self):
        async def handler(*args):
            self.fail("Oversized body reached Django")

        comm = self.communicator(GitHubReadASGI(handler))
        await comm.send_input({"type": "http.request", "body": b"a" * 4096, "more_body": True})
        await comm.send_input({"type": "http.request", "body": b"b", "more_body": True})
        self.assertEqual((await comm.receive_output())["status"], 413)
        await comm.wait()

    async def test_capacity_is_held_until_response_finishes_and_reused(self):
        admitted: asyncio.Queue[bytes] = asyncio.Queue()
        finish = asyncio.Event()

        async def handler(scope, receive, send):
            admitted.put_nowait((await receive())["body"])
            await finish.wait()
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        app = GitHubReadASGI(handler)
        running = [self.communicator(app) for _ in range(4)]
        try:
            for comm in running:
                await comm.send_input({"type": "http.request", "body": b"{}"})
                self.assertEqual(await asyncio.wait_for(admitted.get(), 5), b"{}")
            refused = self.communicator(app)
            self.assertEqual((await refused.receive_output())["status"], 503)
            await refused.wait()
        finally:
            finish.set()
            await asyncio.gather(*(comm.wait() for comm in running))
        next_request = self.communicator(app)
        await next_request.send_input({"type": "http.request", "body": b"{}"})
        self.assertEqual((await next_request.receive_output())["status"], 204)
        await next_request.wait()

    async def test_disconnect_releases_upload_slot(self):
        async def handler(*args):
            self.fail("Disconnected request reached Django")

        app = GitHubReadASGI(handler)
        for _ in range(5):
            comm = self.communicator(app)
            await comm.send_input({"type": "http.disconnect"})
            await comm.wait()
