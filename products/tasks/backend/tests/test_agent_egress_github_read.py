import os
import re
import gzip
import json
import time
import socket
import asyncio
import hashlib
import socketserver
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import nullcontext
from datetime import timedelta
from http.client import parse_headers
from pathlib import Path
from threading import Event, Thread
from typing import Any, TypedDict
from uuid import UUID, uuid4

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache, caches
from django.db import connection
from django.db.models import QuerySet
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

import jwt
import aiohttp
import requests
from aioresponses import CallbackResult, aioresponses
from aioresponses.core import RequestCall
from asgiref.sync import async_to_sync, sync_to_async
from django_redis.cache import RedisCache
from fakeredis import FakeRedis, FakeServer
from parameterized import parameterized
from rest_framework.test import APIClient
from yarl import URL

from posthog.egress.github.limiter import (
    consume_github_installation_sync,
    get_observed_core_limit,
    github_installation_key,
    observed_core_limit_cache_key,
    persist_observed_core_limit,
    remember_observed_core_limit,
)
from posthog.egress.limiter.policies import Priority, resolve_policy
from posthog.egress.transport.async_client import MAX_PENDING_QUOTA_WRITES, SharedDNSResolver, run_sync_egress
from posthog.integrations import IntegrationManager
from posthog.models import OrganizationMembership, Team
from posthog.models.organization_domain import OrganizationDomain
from posthog.redis import TEST_clear_clients, get_client
from posthog.test.authentication_checks import covers_authentication
from posthog.token_bucket import TEST_reset_scripts

from products.access_control.backend.models import AccessControl
from products.security.backend.logic.snapshot import SNAPSHOT_KEY, VERSION_KEY, current_snapshot, write_snapshot
from products.security.backend.tests.helpers import block_rule, enforcing, seed_rules
from products.tasks.backend.logic.services.agent_egress import AgentEgressRegistry
from products.tasks.backend.logic.services.agent_egress_github import (
    AgentEgressGitHubGrants,
    GitHubApiReadCredential,
    GitHubApiReadGrant,
    GitHubReadOperation,
)
from products.tasks.backend.logic.services.agent_egress_github_read import GitHubReadRequest, GitHubReadResult
from products.tasks.backend.models import AgentEgressRegistration, Channel, ChannelMembership, Task, TaskRun
from products.tasks.backend.presentation.views.agent_egress_github import (
    AGENT_EGRESS_GITHUB_PURPOSE,
    AgentEgressGitHubAuthentication,
    AgentEgressGitHubViewSet,
)

KEY = "synthetic-github-executor-key-0000000000"
ROOT = "https://api.github.com/repos/example/repo"


class TestAgentEgressGitHubExecutorContract(SimpleTestCase):
    def test_go_requests_and_python_results_share_the_wire_contract(self) -> None:
        contract = json.loads(
            (
                Path(__file__).parents[2] / "services/egress-proxy/internal/githubread/testdata/executor-contract.json"
            ).read_text()
        )
        registration = contract["registration"]
        with (
            override_settings(AGENT_EGRESS_GITHUB_JWT_SECRETS=[contract["key"]]),
            time_machine.travel(contract["issued"], tick=False),
        ):
            for entry in contract["cases"]:
                with self.subTest(operation=entry["result"]["operation"]):
                    request = GitHubReadRequest.model_validate_json(entry["request"])
                    claims = AGENT_EGRESS_GITHUB_PURPOSE.verify(entry["token"])
                    self.assertEqual(claims["aud"], AGENT_EGRESS_GITHUB_PURPOSE.audience.value)
                    self.assertEqual(claims["team_id"], registration["team_id"])
                    self.assertEqual(claims["sub"], registration["run_id"])
                    self.assertEqual(claims["execution_id"], registration["execution_id"])
                    self.assertEqual(claims["region"], contract["region"])
                    self.assertEqual(claims["operation"], request.operation.value)
                    self.assertEqual(claims["repository"], request.repository)
                    self.assertEqual(claims["body_sha256"], hashlib.sha256(entry["request"].encode()).hexdigest())
                    self.assertEqual(claims["exp"] - claims["iat"], 30)
                    result = GitHubReadResult.model_validate(entry["result"])
                    self.assertEqual(result.model_dump(mode="json"), entry["result"])


class EgressScope(TypedDict):
    team_id: int
    run_id: UUID
    execution_id: UUID


@override_settings(
    AGENT_EGRESS_REGION="test-us",
    AGENT_EGRESS_GITHUB_JWT_SECRETS=[KEY],
    ROOT_URLCONF="products.tasks.backend.agent_egress_github_urls",
    MIDDLEWARE=[
        path
        for path in settings.MIDDLEWARE
        if path != "products.authorization.backend.middleware.AuthorizationSessionMiddleware"
    ],
)
@time_machine.travel("2026-11-12T12:00:00Z", tick=False)
class TestAgentEgressGitHubRead(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        TEST_clear_clients()
        TEST_reset_scripts()
        self.addCleanup(TEST_clear_clients)
        self.addCleanup(TEST_reset_scripts)
        seed_rules()
        self.client = APIClient()
        self.http = aioresponses()
        self.http.start()
        self.addCleanup(self.http.stop)
        self.installation_id = uuid4().int % (2**60) + 1
        self.integration = IntegrationManager.github.oauth.create(
            self.team.id, external_id=str(self.installation_id), config={}
        )
        task = Task.objects.create(team=self.team, created_by=self.user, title="Read pull requests")
        self.task_run = TaskRun.objects.create(
            team=self.team,
            task=task,
            status=TaskRun.Status.IN_PROGRESS,
            github_api_read_access={
                "repositories": [
                    {"repository": "example/repo", "repository_id": 1, "operations": list(GitHubReadOperation)}
                ]
            },
            state={
                "sandbox_id": "sb-api",
                "sandbox_backend": "modal",
                "github_read_access": True,
                "agent_egress_git_reads": True,
            },
        )
        self.scope: EgressScope = {"team_id": self.team.id, "run_id": self.task_run.id, "execution_id": uuid4()}
        self.registry = AgentEgressRegistry(region="test-us")
        self.registry.register(
            **self.scope,
            actor_id=self.user.id,
            authority="run-a.egress.example.com",
            relay_key_sha256="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            sandbox_id="sb-api",
        )
        self.grants = AgentEgressGitHubGrants(region="test-us")
        self.credential = GitHubApiReadCredential(
            repository="example/repo",
            repository_id=1,
            integration_ref=self.integration.reference,
            installation_id=self.installation_id,
            operations=tuple(GitHubReadOperation),
            token="synthetic-upstream-token",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        self.version = uuid4()
        self.grants.publish(
            integration_ref=self.integration.reference,
            installation_id=self.installation_id,
            **self.scope,
            credentials=(self.credential,),
            version=self.version,
            previous_version=None,
        )
        self.url = (
            f"/api/projects/{self.team.id}/internal/agent_egress/runs/{self.task_run.id}"
            f"/executions/{self.scope['execution_id']}/github_read/"
        )
        self.payload = {"operation": "pull_request_list", "repository": "example/repo"}
        quota_executor = ThreadPoolExecutor(max_workers=MAX_PENDING_QUOTA_WRITES)
        self.enterContext(patch("posthog.egress.transport.async_client._quota_executor", quota_executor))
        self.addCleanup(quota_executor.shutdown, wait=True)

    def mock_response(self, url: str, **kwargs: Any) -> None:
        self.http.get(re.compile(re.escape(url) + r"(?:\?.*)?$"), repeat=True, **kwargs)

    @property
    def sent_requests(self) -> list[tuple[URL, RequestCall]]:
        return [(url, call) for (_, url), calls in self.http.requests.items() for call in calls]

    def signed(self, body: bytes, **claims: object) -> dict[str, str]:
        payload = json.loads(body)
        token = AGENT_EGRESS_GITHUB_PURPOSE.mint(
            {
                "team_id": self.team.id,
                "sub": str(self.task_run.id),
                "execution_id": str(self.scope["execution_id"]),
                "region": "test-us",
                "operation": payload.get("operation"),
                "repository": payload.get("repository"),
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "iat": int(timezone.now().timestamp()),
                **claims,
            }
        )
        return {"Authorization": f"Bearer {token}"}

    def send(self, payload: dict | None = None, **kwargs):
        body = json.dumps(payload if payload is not None else self.payload).encode()
        return self.client.post(
            self.url, body, content_type="application/json", secure=True, headers=self.signed(body), **kwargs
        )

    @parameterized.expand(
        [
            (
                "pull_request_list",
                "/repos/example/repo/pulls",
                {"state": "open"},
                {"number": 7, "url": f"{ROOT}/pulls/7", "base": {"repo": {"id": 1, "full_name": "example/repo"}}},
            ),
            (
                "pull_request_get",
                "/repos/example/repo/pulls/7",
                {"pull_number": 7},
                {"number": 7, "url": f"{ROOT}/pulls/7", "base": {"repo": {"id": 1, "full_name": "example/repo"}}},
            ),
        ]
    )
    @covers_authentication(AgentEgressGitHubAuthentication)
    def test_scoped_operations(self, operation: str, path: str, parameters: dict, item: dict) -> None:
        upstream_item = {
            **item,
            "temp_clone_token": "synthetic-clone-token",
            "unknown": {"token": "synthetic-nested-token"},
        }
        if operation in ("pull_request_get", "pull_request_list"):
            upstream_item["head"] = {"sha": "abc123", "repo": {"id": 123, "temp_clone_token": "synthetic-repo-token"}}
            item["head"] = {"sha": "abc123", "repo": {"id": 123}}
        upstream = upstream_item if operation == "pull_request_get" else [upstream_item]
        self.mock_response(f"https://api.github.com{path}", payload=upstream)
        result = self.send({**self.payload, "operation": operation, **parameters})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(
            result.json(),
            {
                "operation": operation,
                "repository": "example/repo",
                "credential_version": str(self.version),
                "items": [item],
                "next_page": None,
                "incomplete": False,
            },
        )
        self.assertEqual(result["Cache-Control"], "no-store")
        url, sent = self.sent_requests[0]
        self.assertEqual(sent.kwargs["headers"]["Authorization"], "Bearer synthetic-upstream-token")
        self.assertEqual(sent.kwargs["headers"]["Accept-Encoding"], "identity")
        self.assertNotIn("body_sha256", str(sent.kwargs["headers"]))
        self.assertNotIn("synthetic-upstream-token", result.content.decode())

    @parameterized.expand(
        [
            ("sub", "other-run", 403),
            ("execution_id", "other-execution", 403),
            ("region", "elsewhere", 403),
            ("operation", "pull_request_get", 403),
            ("repository", "example/foreign", 403),
            ("body_sha256", "0" * 64, 403),
            ("iat", None, 401),
            ("iat", 0, 403),
            ("team_id", -1, 401),
        ]
    )
    def test_rejects_mismatched_authority(self, claim: str, value: object, status: int) -> None:
        body = json.dumps(self.payload).encode()
        result = self.client.post(
            self.url, body, content_type="application/json", secure=True, headers=self.signed(body, **{claim: value})
        )
        self.assertEqual(result.status_code, status)
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand(
        [
            ("key",),
            ("audience",),
            ("long_lived",),
            ("expired",),
            ("absent",),
            ("unconfigured",),
        ]
    )
    def test_authentication_is_dedicated_and_short_lived(self, mismatch: str) -> None:
        body = json.dumps(self.payload).encode()
        headers = self.signed(body)
        claims = jwt.decode(headers["Authorization"][7:], options={"verify_signature": False})
        if mismatch == "audience":
            claims["aud"] = "posthog:agent_egress_credentials"
        elif mismatch == "long_lived":
            claims["exp"] += 1
        elif mismatch == "expired":
            claims["exp"] = int(timezone.now().timestamp())
        headers["Authorization"] = "Bearer " + jwt.encode(
            claims, KEY if mismatch != "key" else "synthetic-registry-key-00000000000", algorithm="HS256"
        )
        if mismatch == "absent":
            headers = {}
        with override_settings(AGENT_EGRESS_GITHUB_JWT_SECRETS=[] if mismatch == "unconfigured" else [KEY]):
            result = self.client.post(self.url, body, content_type="application/json", secure=True, headers=headers)
        self.assertEqual(result.status_code, 403 if mismatch == "long_lived" else 401)
        self.assertEqual(len(self.sent_requests), 0)

    def test_service_key_overlap(self) -> None:
        body = json.dumps(self.payload).encode()
        headers = self.signed(body)
        self.mock_response(f"{ROOT}/pulls", payload=[])
        with override_settings(AGENT_EGRESS_GITHUB_JWT_SECRETS=["synthetic-new-key-0000000000000000", KEY]):
            result = self.client.post(self.url, body, content_type="application/json", secure=True, headers=headers)
        self.assertEqual(result.status_code, 200)
        with override_settings(AGENT_EGRESS_GITHUB_JWT_SECRETS=["synthetic-new-key-0000000000000000"]):
            result = self.client.post(self.url, body, content_type="application/json", secure=True, headers=headers)
        self.assertEqual(result.status_code, 401)

    @parameterized.expand(
        [
            ({"url": "https://example.com"},),
            ({"q": "repo:example/foreign"},),
            ({"page": 0},),
            ({"per_page": 101},),
            ({"page": True},),
            ({"operation": "push"},),
            ({"repository": "example/repo/../foreign"},),
            ({"pull_number": 1},),
            ({"operation": "pull_request_get"},),
            ({"operation": "pull_request_get", "pull_number": -1},),
            (
                {
                    "operation": "pull_request_search",
                    "merged_after": "2026-01-01",
                    "merged_before": "2026-01-02",
                    "title": 'x" repo:example/foreign',
                },
            ),
            ({"operation": "pull_request_search", "merged_after": "2026-01-02", "merged_before": "2026-01-01"},),
        ]
    )
    def test_rejects_unbounded_parameters(self, change: dict) -> None:
        self.assertEqual(self.send({**self.payload, **change}).status_code, 400)
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand([("remote", 403), ("insecure", 503), ("large", 413), ("query", 400), ("malformed", 400)])
    def test_private_request_boundary(self, case: str, status: int) -> None:
        body = json.dumps(self.payload).encode()
        headers = self.signed(body)
        if case == "large":
            body += b" " * 4096
        elif case == "malformed":
            body = b"{"
        result = self.client.post(
            self.url + ("?page=2" if case == "query" else ""),
            body,
            content_type="application/json",
            secure=case != "insecure",
            headers=headers,
            REMOTE_ADDR="10.1.1.1" if case == "remote" else "127.0.0.1",
        )
        self.assertEqual(result.status_code, status)
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand([("foreign_repository",), ("revoked",), ("expired",), ("cancelled",)])
    def test_denies_missing_authority_before_dispatch(self, case: str) -> None:
        if case == "foreign_repository":
            self.payload["repository"] = "example/foreign"
        elif case == "revoked":
            self.registry.revoke(**self.scope)
        elif case == "expired":
            AgentEgressRegistration.objects.for_team(self.team.id).filter(
                execution_id=self.scope["execution_id"]
            ).update(lease_expires_at=timezone.now())
        else:
            TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.CANCELLED)
        self.assertEqual(self.send().status_code, 404)
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand([("revoke",), ("rotate",), ("cancel",), ("disconnect",)])
    def test_withholds_results_when_authority_changes_in_flight(self, change: str) -> None:
        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if change == "revoke":
                self.registry.revoke(**self.scope)
            elif change == "rotate":
                self.grants.publish(
                    integration_ref=self.integration.reference,
                    installation_id=self.installation_id,
                    **self.scope,
                    credentials=(self.credential,),
                    version=uuid4(),
                    previous_version=self.version,
                )
            elif change == "disconnect":
                IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
            else:
                TaskRun.objects.filter(id=self.task_run.id).update(status=TaskRun.Status.CANCELLED)
            return CallbackResult(status=200, body="[]")

        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(upstream))
        result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(result.json()["detail"], "github_grant_changed")

    @parameterized.expand(
        [("before", "integration"), ("during", "integration"), ("before", "channel"), ("during", "channel")]
    )
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_actor_access_withdrawal_prevents_reads(self, stage: str, resource: str) -> None:
        OrganizationMembership.objects.filter(organization=self.organization, user=self.user).update(level=1)
        channel = Channel.objects.for_team(self.team.id).create(
            team=self.team, name="Synthetic private channel", channel_type=Channel.ChannelType.PRIVATE
        )
        ChannelMembership.objects.for_team(self.team.id).create(team=self.team, channel=channel, user=self.user)
        Task.objects.filter(id=self.task_run.task_id, team_id=self.team.id).update(channel=channel)

        def withdraw() -> None:
            if resource == "channel":
                ChannelMembership.objects.for_team(self.team.id).filter(channel=channel, user=self.user).delete()
            else:
                AccessControl.objects.create(
                    team=self.team, resource="integration", resource_id=str(self.integration.id), access_level="none"
                )

        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if stage == "during":
                withdraw()
            return CallbackResult(status=200, body="[]")

        if stage == "before":
            withdraw()
        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(upstream))
        result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(len(self.sent_requests), int(stage == "during"))

    @parameterized.expand([("before",), ("during",)])
    def test_account_block_prevents_reads(self, stage: str) -> None:
        self.user.email = "reader@example.com"
        self.user.save(update_fields=["email"])
        current_snapshot(require_available=True)

        def block() -> None:
            assert write_snapshot(
                "new-block", [block_rule(targetType="user_uuid", targetValue=str(self.user.uuid))]
            ).applied

        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if stage == "during":
                block()
            return CallbackResult(status=200, body="[]")

        if stage == "before":
            block()
        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(upstream))
        with enforcing("app"):
            result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(len(self.sent_requests), int(stage == "during"))

    @parameterized.expand([("before", "missing"), ("during", "missing"), ("before", "outage"), ("during", "outage")])
    def test_account_policy_unavailability_prevents_reads(self, stage: str, failure: str) -> None:
        current_snapshot(require_available=True)
        outage = patch("products.security.backend.logic.snapshot.get_client", side_effect=ConnectionError("down"))
        self.addCleanup(outage.stop)

        def make_unavailable() -> None:
            if failure == "missing":
                get_client().delete(SNAPSHOT_KEY, VERSION_KEY)
            else:
                outage.start()

        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if stage == "during":
                make_unavailable()
            return CallbackResult(status=200, body="[]")

        if stage == "before":
            make_unavailable()
        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(upstream))
        result = self.send()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(len(self.sent_requests), int(stage == "during"))

    @parameterized.expand([("before",), ("during",)])
    def test_verified_domain_policy_blocks_existing_members(self, stage: str) -> None:
        OrganizationDomain.objects.create(
            organization=self.organization, domain="verified.example.com", verified_at=timezone.now()
        )

        def enforce() -> None:
            self.organization.enforce_verified_domains = True
            self.organization.save(update_fields=["enforce_verified_domains"])

        def upstream(_url: URL, **kwargs: object) -> CallbackResult:
            if stage == "during":
                enforce()
            return CallbackResult(status=200, body="[]")

        if stage == "before":
            enforce()
        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(upstream))
        result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(len(self.sent_requests), int(stage == "during"))
        self.assertTrue(self.organization.members.filter(id=self.user.id).exists())

    def test_withdrawal_during_final_connection_check_discards_result(self) -> None:
        self.mock_response(f"{ROOT}/pulls", payload=[])
        original = AgentEgressGitHubGrants._connection_matches

        def connection_check(
            grants: AgentEgressGitHubGrants, team_id: int, credential: GitHubApiReadCredential | GitHubApiReadGrant
        ) -> bool:
            valid = original(grants, team_id, credential)
            if self.sent_requests:
                self.grants.clear(**self.scope, version=self.version)
            return valid

        with patch.object(AgentEgressGitHubGrants, "_connection_matches", autospec=True, side_effect=connection_check):
            result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(result.json()["detail"], "github_grant_changed")

    def test_configured_proxy_preserves_the_granted_credential(self) -> None:
        received: list[tuple[str, str | None]] = []

        class Proxy(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(3)
                request_line = self.rfile.readline().decode().strip()
                received.append((request_line, parse_headers(self.rfile).get("Authorization")))
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]")

        self.http.stop()
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Proxy) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with (
                    patch(
                        "posthog.egress.github.transport._API_URL",
                        "http://github.example.com",
                    ),
                    patch.dict(
                        os.environ,
                        {"http_proxy": f"http://127.0.0.1:{server.server_address[1]}", "no_proxy": ""},
                    ),
                ):
                    result = self.send()
                self.assertEqual(result.status_code, 200)
                self.assertEqual(len(received), 1)
                self.assertTrue(received[0][0].startswith("GET http://github.example.com/repos/example/repo/pulls?"))
                self.assertEqual(received[0][1], "Bearer synthetic-upstream-token")
            finally:
                server.shutdown()
                worker.join(timeout=3)

    @parameterized.expand([("lease", False), ("lease", True), ("credential", False), ("credential", True)])
    def test_expiry_is_checked_after_the_final_registration_read(self, expiry: str, expired: bool) -> None:
        self.mock_response(f"{ROOT}/pulls", payload=[])
        deadline = timezone.now() + timedelta(seconds=30) if expiry == "lease" else self.credential.expires_at
        AgentEgressRegistration.objects.for_team(self.team.id).filter(execution_id=self.scope["execution_id"]).update(
            lease_expires_at=deadline + (timedelta(seconds=30) if expiry == "credential" else timedelta())
        )

        def finish_read(
            execute: Callable[..., object], sql: str, params: object, many: bool, context: dict[str, object]
        ) -> object:
            result = execute(sql, params, many, context)
            if (
                sql.startswith("SELECT")
                and '"posthog_agent_egress_registration"' in sql
                and '"github_api_read_grant_version" = ' in sql
                and self.sent_requests
            ):
                traveller.move_to(deadline - (timedelta() if expired else timedelta(microseconds=1)))
            return result

        with time_machine.travel(timezone.now(), tick=False) as traveller, connection.execute_wrapper(finish_read):
            result = self.send()

        self.assertEqual(result.status_code, 404 if expired else 200, result.content)
        if expired:
            self.assertEqual(result.json(), {"detail": "github_grant_changed"})
        self.assertEqual(len(self.sent_requests), 1)

    @parameterized.expand(
        [("delete",), ("credential_expiry",), ("scope",), ("provider",), ("actor",), ("domain",), ("connection",)]
    )
    def test_release_checks_after_waiting_for_authority_locks(self, change: str) -> None:
        self.mock_response(f"{ROOT}/pulls", payload=[])
        original = QuerySet.first

        def lock_wait(queryset: QuerySet) -> Any:
            if queryset.model is Task and queryset.query.select_for_update:
                if change == "delete":
                    self.task_run.task.soft_delete(capture_fn=lambda *args, **kwargs: None)
                elif change == "credential_expiry":
                    traveller.move_to(self.credential.expires_at)
                    AgentEgressRegistration.objects.for_team(self.team.id).filter(
                        execution_id=self.scope["execution_id"]
                    ).update(lease_expires_at=timezone.now() + timedelta(seconds=30))
                elif change == "domain":
                    OrganizationDomain.objects.create(
                        organization=self.organization, domain="verified.example.com", verified_at=timezone.now()
                    )
                    self.organization.enforce_verified_domains = True
                    self.organization.save(update_fields=["enforce_verified_domains"])
                elif change == "connection":
                    IntegrationManager.github.oauth.delete(self.team.id, self.integration.id)
                elif change == "scope":
                    TaskRun.objects.filter(id=self.task_run.id).update(github_api_read_access=None)
                elif change == "provider":
                    Task.objects.filter(id=self.task_run.task_id).update(options={"github_access": "none"})
                else:
                    TaskRun.update_state_atomic(
                        self.task_run.id, updates={"interaction_origin": "slack", "slack_actor_user_id": -1}
                    )
            return original(queryset)

        with (
            time_machine.travel(timezone.now(), tick=False) as traveller,
            patch.object(QuerySet, "first", autospec=True, side_effect=lock_wait),
        ):
            result = self.send()
        self.assertEqual(result.status_code, 404)
        self.assertEqual(result.json(), {"detail": "github_grant_changed"})
        self.assertEqual(len(self.sent_requests), 1)

    @parameterized.expand([(200,), (503,)])
    def test_concurrent_requests_for_the_same_team_are_shed_and_the_slot_is_released(
        self, upstream_status: int
    ) -> None:
        other_team = Team.objects.create(organization=self.organization)

        def while_inflight(_url: URL, **kwargs: object) -> CallbackResult:
            denied = self.send()
            self.assertEqual(denied.status_code, 429)
            self.assertEqual(denied.json(), {"detail": "github_concurrency_exhausted"})
            body = json.dumps(self.payload).encode()
            other = self.client.post(
                self.url.replace(f"/projects/{self.team.id}/", f"/projects/{other_team.id}/"),
                body,
                content_type="application/json",
                secure=True,
                headers=self.signed(body, team_id=other_team.id),
            )
            self.assertEqual(other.status_code, 404)
            self.assertEqual(other.json(), {"detail": "github_grant_not_found"})
            return CallbackResult(status=upstream_status, body="[]")

        self.mock_response(f"{ROOT}/pulls", callback=sync_to_async(while_inflight))
        result = self.send()
        self.assertEqual(result.status_code, 200 if upstream_status == 200 else 502)
        self.http.clear()
        self.mock_response(f"{ROOT}/pulls", payload=[])
        self.assertEqual(self.send().status_code, 200)

    @override_settings(ROOT_URLCONF="posthog.urls")
    def test_shared_api_does_not_expose_the_executor(self) -> None:
        from django.urls import resolve

        for path in (self.url, self.url.replace("/projects/", "/environments/")):
            self.assertIsNot(getattr(resolve(path).func, "cls", None), AgentEgressGitHubViewSet)

    def test_disconnect_keeps_team_admission_until_budget_check_finishes(self) -> None:
        started = asyncio.Event()
        release = Event()
        calls: list[int] = []

        async def exercise() -> None:
            loop = asyncio.get_running_loop()

            def consume(*args: object, **kwargs: object) -> bool:
                calls.append(1)
                loop.call_soon_threadsafe(started.set)
                if not release.wait(5):
                    raise TimeoutError("Admission test was not released")
                return True

            with (
                ThreadPoolExecutor(max_workers=4) as executor,
                patch("posthog.egress.transport.async_client._sync_executor", executor),
                patch("posthog.egress.github.transport._github_client._consume", side_effect=consume),
            ):
                request = asyncio.create_task(sync_to_async(self.send)())
                try:
                    await asyncio.wait_for(started.wait(), timeout=1)
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                    for _ in range(5):
                        denied = await sync_to_async(self.send)()
                        self.assertEqual(denied.status_code, 503, denied.content)
                        self.assertEqual(denied.json(), {"detail": "github_unavailable"})
                    self.assertEqual(calls, [1])
                    self.assertEqual(self.sent_requests, [])
                finally:
                    release.set()
                    await asyncio.gather(request, return_exceptions=True)
            self.mock_response(f"{ROOT}/pulls", payload=[])
            result = await sync_to_async(self.send)()
            self.assertEqual(result.status_code, 200, result.content)

        async_to_sync(exercise)()

    @parameterized.expand(
        [
            (302, {"Location": "https://example.com"}, 502, "github_upstream_error", None),
            (200, {"Content-Encoding": "gzip"}, 502, "github_invalid_response", None),
            (429, {"Content-Encoding": "gzip", "Retry-After": "12"}, 429, "github_rate_limited", "12"),
            (403, {"Content-Encoding": "gzip", "Retry-After": "12"}, 429, "github_rate_limited", "12"),
            (403, {"Content-Encoding": "gzip", "X-RateLimit-Remaining": "0"}, 429, "github_rate_limited", "60"),
        ]
    )
    def test_unsupported_response_is_closed_before_reading_its_body(
        self, status: int, headers: dict[str, str], expected_status: int, code: str, retry_after: str | None
    ) -> None:
        self.mock_response(f"{ROOT}/pulls", status=status, headers=headers)
        with patch.object(aiohttp.StreamReader, "iter_chunked", side_effect=AssertionError("Body was read")):
            result = self.send()
        self.assertEqual(result.status_code, expected_status)
        self.assertEqual(result.json(), {"detail": code})
        self.assertEqual(result.get("Retry-After"), retry_after)
        self.assertEqual(len(self.sent_requests), 1)

    @parameterized.expand([("success", 200), ("timeout", 504)])
    def test_quota_cache_timeout_preserves_result_and_releases_admission(self, case: str, expected_status: int) -> None:
        attempted = Event()
        attempts: list[bytes] = []
        release = Event()

        class StalledRedis(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                while line := self.rfile.readline():
                    parts = []
                    for _ in range(int(line[1:])):
                        size = int(self.rfile.readline()[1:])
                        parts.append(self.rfile.read(size))
                        self.rfile.read(2)
                    if parts[0].upper() == b"SET":
                        attempts.append(parts[1])
                        attempted.set()
                        release.wait(1)
                    try:
                        self.wfile.write(b"$-1\r\n" if parts[0].upper() == b"GET" else b"+OK\r\n")
                    except (BrokenPipeError, ConnectionResetError):
                        return

        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), StalledRedis) as server:
            server.daemon_threads = True
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            worker.start()
            cache_url = (
                f"redis://127.0.0.1:{server.server_address[1]}/0"
                "?socket_timeout=20&socket_connect_timeout=20&retry_on_timeout=1"
            )
            cache = RedisCache(cache_url, {"KEY_PREFIX": "synthetic-quota", "OPTIONS": {}})
            clients = []

            def bounded_client(url: str, *, socket_timeout: float, socket_connect_timeout: float):
                with override_settings(TEST=False):
                    client = get_client(
                        url, socket_timeout=socket_timeout, socket_connect_timeout=socket_connect_timeout
                    )
                clients.append(client)
                return client

            try:
                self.mock_response(
                    f"{ROOT}/pulls", payload=[], headers={"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"}
                )
                with (
                    patch("posthog.egress.github.limiter.cache", cache),
                    patch("posthog.egress.github.limiter.caches", {"default": cache}),
                    patch.dict(settings.CACHES["default"], {"LOCATION": cache_url}),
                    patch("posthog.egress.github.limiter.get_client", side_effect=bounded_client),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read._read_response",
                        side_effect=TimeoutError() if case == "timeout" else None,
                        return_value=b"[]",
                    ),
                ):
                    started = time.monotonic()
                    result = self.send()
                    elapsed = time.monotonic() - started
                    self.assertTrue(attempted.wait(1))
                self.assertEqual(result.status_code, expected_status)
                if case == "timeout":
                    self.assertEqual(result.json(), {"detail": "github_timeout"})
                self.assertTrue(attempted.is_set())
                self.assertEqual(len(attempts), 1)
                self.assertLess(elapsed, 0.75)
                redis_connection = clients[0].connection_pool.make_connection()
                self.assertEqual(redis_connection.socket_timeout, 0.2)
                self.assertEqual(redis_connection.socket_connect_timeout, 0.2)
                self.assertEqual(get_observed_core_limit(str(self.installation_id)), 5000)
                self.mock_response(f"{ROOT}/pulls", payload=[])
                self.assertEqual(self.send().status_code, 200)
            finally:
                release.set()
                for client in clients:
                    client.close()
                    client.connection_pool.disconnect()
                cache.close()
                server.shutdown()
                worker.join(timeout=3)

    @parameterized.expand(
        [
            ("redirect", 302, "", {"Location": "https://example.com"}, 502, "github_upstream_error"),
            ("rate_limit", 429, "private upstream error", {"Retry-After": "12"}, 429, "github_rate_limited"),
            ("body_rate_limit", 403, "rate limit exceeded", {}, 429, "github_rate_limited"),
            ("auth", 401, "private upstream error", {}, 502, "github_upstream_error"),
            ("malformed", 200, "not json", {}, 502, "github_invalid_response"),
            (
                "non_json_number",
                200,
                '[{"number":7,"url":"' + ROOT + '/pulls/7","score":NaN}]',
                {},
                502,
                "github_invalid_response",
            ),
            (
                "foreign",
                200,
                '[{"number":7,"url":"https://api.github.com/repos/example/foreign/pulls/7"}]',
                {},
                502,
                "github_repository_mismatch",
            ),
            *[
                (
                    f"noncanonical_{suffix_name}",
                    200,
                    '[{"number":7,"url":"' + ROOT + "/pulls/7" + suffix + '"}]',
                    {},
                    502,
                    "github_repository_mismatch",
                )
                for suffix_name, suffix in (("params", ";unexpected"), ("fragment", "#fragment"), ("query", "?x=1"))
            ],
            ("oversized", 200, " " * (2 * 1024 * 1024 + 1), {}, 502, "github_response_too_large"),
        ]
    )
    def test_upstream_errors_are_bounded_and_redacted(
        self, _case: str, upstream_status: int, body: str, headers: dict[str, str], status: int, code: str
    ) -> None:
        self.mock_response(
            f"{ROOT}/pulls",
            body=body,
            status=upstream_status,
            headers={**headers, "X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"},
        )
        result = self.send()
        self.assertEqual(result.status_code, status, result.content)
        self.assertEqual(result.json(), {"detail": code})
        self.assertEqual(len(self.sent_requests), 1)
        self.assertEqual(get_observed_core_limit(str(self.installation_id)), 5000 if upstream_status == 200 else None)
        if upstream_status == 429:
            self.assertEqual(result["Retry-After"], "12")

    def test_failed_response_does_not_restore_stale_quota_tier(self) -> None:
        stale = requests.Response()
        stale.status_code = 200
        stale.headers.update({"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "15000"})
        installation_id = str(self.installation_id)
        self.assertTrue(remember_observed_core_limit(installation_id, stale, persist=False))

        cache_key = observed_core_limit_cache_key(installation_id)
        cache.set(cache_key, 5000, 60)
        self.mock_response(f"{ROOT}/pulls", status=404, payload={"message": "Not Found"})

        with (
            ThreadPoolExecutor(max_workers=MAX_PENDING_QUOTA_WRITES) as executor,
            patch("posthog.egress.transport.async_client._quota_executor", executor),
        ):
            result = self.send()

        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json(), {"detail": "github_upstream_error"})
        self.assertEqual(cache.get(cache_key), 5000)

    def test_transport_timeout_is_retryable(self) -> None:
        self.mock_response(f"{ROOT}/pulls", exception=TimeoutError("secret upstream details"))
        result = self.send()
        self.assertEqual(result.status_code, 504)
        self.assertEqual(result.json(), {"detail": "github_timeout"})

    def test_saturated_quota_writes_keep_reads_and_local_observations(self) -> None:
        release = Event()
        self.mock_response(
            f"{ROOT}/pulls", payload=[], headers={"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"}
        )

        async def exercise() -> None:
            loop = asyncio.get_running_loop()
            started = asyncio.Queue[None]()

            def blocked() -> None:
                loop.call_soon_threadsafe(started.put_nowait, None)
                if not release.wait(5):
                    raise TimeoutError("Quota test was not released")

            with (
                ThreadPoolExecutor(max_workers=MAX_PENDING_QUOTA_WRITES) as executor,
                patch("posthog.egress.transport.async_client._quota_executor", executor),
            ):
                pending = [
                    asyncio.create_task(run_sync_egress(blocked, write_key=f"blocked-{index}"))
                    for index in range(MAX_PENDING_QUOTA_WRITES)
                ]
                try:
                    for _ in pending:
                        await asyncio.wait_for(started.get(), timeout=1)
                    for task in pending:
                        task.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    result = await asyncio.wait_for(sync_to_async(self.send)(), timeout=2)
                    self.assertEqual(result.status_code, 200, result.content)
                    self.assertEqual(get_observed_core_limit(str(self.installation_id)), 5000)
                    self.assertIsNone(cache.get(observed_core_limit_cache_key(str(self.installation_id))))
                finally:
                    release.set()
                    await asyncio.gather(*pending, return_exceptions=True)

        async_to_sync(exercise)()

    @parameterized.expand(
        [("body_complete",), ("body_timeout",), ("cache_timeout",), ("cache_cancel",), ("cache_complete",)]
    )
    def test_header_quota_observation_preserves_order_and_socket_deadline(self, phase: str) -> None:
        from products.tasks.backend.logic.services.agent_egress_github_read import (
            GitHubReadError,
            GitHubReadRequest,
            _fetch_github,
        )

        published = asyncio.Event()
        release_body = asyncio.Event()
        disconnected = asyncio.Event()
        release_cache = Event()
        loop: asyncio.AbstractEventLoop

        def observe(*args: Any, **kwargs: Any) -> None:
            persist_observed_core_limit(*args, **kwargs)
            loop.call_soon_threadsafe(published.set)
            if phase.startswith("cache_") and not release_cache.wait(3):
                raise TimeoutError("Cache test was not released")

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nX-RateLimit-Resource: core\r\nX-RateLimit-Limit: 15000\r\n"
                    b"Content-Length: 2\r\nConnection: close\r\n\r\n["
                )
                await writer.drain()
                if phase in ("body_complete", "cache_complete"):
                    await release_body.wait()
                    writer.write(b"]")
                    await writer.drain()
                await reader.read()
                disconnected.set()
            finally:
                writer.close()
                await writer.wait_closed()

        async def exercise() -> None:
            nonlocal loop
            loop = asyncio.get_running_loop()
            async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                with (
                    patch(
                        "posthog.egress.github.transport._API_URL",
                        f"http://127.0.0.1:{port}",
                    ),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                        30 if phase == "cache_cancel" else 1,
                    ),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read.persist_observed_core_limit",
                        side_effect=observe,
                    ),
                    patch("requests.utils.get_environ_proxies", return_value={}),
                    patch("posthog.egress.github.transport._github_client._consume", return_value=True),
                ):
                    request = GitHubReadRequest(
                        operation=GitHubReadOperation.PULL_REQUEST_LIST, repository="example/repo"
                    )
                    task = asyncio.create_task(sync_to_async(_fetch_github)(request, self.credential))
                    try:
                        await asyncio.wait_for(published.wait(), timeout=2)
                        self.assertEqual(get_observed_core_limit(str(self.installation_id)), 15000)
                        self.assertFalse(task.done())
                        if phase == "cache_cancel":
                            task.cancel()
                        if phase == "cache_complete":
                            release_body.set()
                        if not phase.startswith("cache_"):
                            newer = requests.Response()
                            newer.status_code = 200
                            newer.headers.update({"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"})
                            await asyncio.to_thread(remember_observed_core_limit, str(self.installation_id), newer)
                            release_body.set()
                        await asyncio.wait_for(disconnected.wait(), timeout=2)
                        if phase in ("body_complete", "cache_complete"):
                            self.assertEqual(await task, [])
                        elif phase == "cache_cancel":
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(task, timeout=1)
                        else:
                            with self.assertRaises(GitHubReadError) as error:
                                await asyncio.wait_for(task, timeout=1)
                            self.assertEqual(error.exception.code, "github_timeout")
                        release_cache.set()
                        if not phase.startswith("cache_"):
                            self.assertEqual(get_observed_core_limit(str(self.installation_id)), 5000)
                            self.assertEqual(cache.get(observed_core_limit_cache_key(str(self.installation_id))), 5000)
                    finally:
                        release_cache.set()
                        release_body.set()
                        await asyncio.gather(task, return_exceptions=True)

        self.http.stop()
        async_to_sync(exercise)()

    @parameterized.expand([("upstream_dns",), ("agent_cache",)])
    def test_temporary_loop_deadline_returns_before_dns_recovers(self, phase: str) -> None:
        from products.tasks.backend.logic.services.agent_egress_github_read import (
            GitHubReadError,
            GitHubReadRequest,
            _fetch_github,
        )

        started = Event()
        release = Event()
        received: list[bytes] = []
        backend = caches["default"]
        original_cache_get = backend.get

        def delayed_cache_get(key: str, *args: Any, **kwargs: Any) -> Any:
            if key == observed_core_limit_cache_key(str(self.installation_id)):
                started.set()
                if not release.wait(5):
                    raise TimeoutError("Cache test was not released")
            return original_cache_get(key, *args, **kwargs)

        def resolve(
            host: str, port: int, *_args: object, **_kwargs: object
        ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
            started.set()
            if not release.wait(5):
                raise TimeoutError("DNS test was not released")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        class Upstream(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                received.append(self.rfile.readline())
                parse_headers(self.rfile)
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")

        self.http.stop()
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Upstream) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with (
                    patch("posthog.egress.github.limiter.cache", backend),
                    patch("socket.getaddrinfo", side_effect=resolve)
                    if phase == "upstream_dns"
                    else patch.object(backend, "get", side_effect=delayed_cache_get),
                    patch("requests.utils.get_environ_proxies", return_value={}),
                    patch(
                        "posthog.egress.github.transport._API_URL",
                        f"http://{'temporary.example.com' if phase == 'upstream_dns' else '127.0.0.1'}:{server.server_address[1]}",
                    ),
                    patch("posthog.egress.github.transport._github_client._consume", return_value=True),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                        0.1,
                    ),
                    ThreadPoolExecutor(max_workers=1) as callers,
                ):
                    request = GitHubReadRequest(
                        operation=GitHubReadOperation.PULL_REQUEST_LIST, repository="example/repo"
                    )
                    pending = callers.submit(_fetch_github, request, self.credential)
                    try:
                        self.assertTrue(started.wait(1))
                        done, _ = wait({pending}, timeout=1)
                        self.assertIn(pending, done)
                        with self.assertRaises(GitHubReadError) as error:
                            pending.result()
                        self.assertEqual(error.exception.code, "github_timeout")
                        self.assertEqual(received, [])
                    finally:
                        release.set()
                    self.assertEqual(_fetch_github(request, self.credential), [])
                    self.assertEqual(len(received), 1)
            finally:
                release.set()
                server.shutdown()
                worker.join(timeout=3)

    def test_repeated_dns_timeouts_leave_executor_capacity_and_no_late_requests(self) -> None:
        from products.tasks.backend.logic.services.agent_egress_github_read import GitHubReadRequest, _request_github

        release = Event()
        lookups: list[str] = []
        received: list[bytes] = []
        started = asyncio.Event()
        loop: asyncio.AbstractEventLoop

        def resolve(host: str, port: int, *_args: Any, **kwargs: Any) -> list:
            lookups.append(host)
            loop.call_soon_threadsafe(started.set)
            if not release.wait(3):
                raise TimeoutError("DNS test was not released")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                received.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n[]")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        async def exercise() -> None:
            nonlocal loop
            with ThreadPoolExecutor(max_workers=8) as executor:
                loop = asyncio.get_running_loop()
                loop.set_default_executor(executor)
                async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
                    port = server.sockets[0].getsockname()[1]
                    request = GitHubReadRequest(
                        operation=GitHubReadOperation.PULL_REQUEST_LIST, repository="example/repo"
                    )

                    async def send() -> requests.Response:
                        response = requests.Response()
                        await _request_github(request, self.credential, response, None)
                        return response

                    try:
                        with (
                            patch("socket.getaddrinfo", side_effect=resolve),
                            patch("requests.utils.get_environ_proxies", return_value={}),
                            patch(
                                "posthog.egress.github.transport._API_URL",
                                f"http://blocked.example.com:{port}",
                            ),
                            patch("posthog.egress.github.transport._github_client._consume", return_value=True),
                            patch(
                                "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                                0.1,
                            ),
                        ):
                            with patch(
                                "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                                30,
                            ):
                                first = asyncio.create_task(send())
                                await asyncio.wait_for(started.wait(), timeout=1)
                                first.cancel()
                                with self.assertRaises(asyncio.CancelledError):
                                    await first
                            for _ in range(2):
                                outcomes = await asyncio.gather(
                                    *(send() for _ in range(32)),
                                    return_exceptions=True,
                                )
                                self.assertTrue(
                                    all(isinstance(value, (TimeoutError, aiohttp.ClientError)) for value in outcomes)
                                )
                            self.assertEqual(len(lookups), 1)
                            self.assertTrue(await asyncio.wait_for(loop.run_in_executor(None, lambda: True), timeout=1))
                            release.set()
                            await asyncio.wait_for(
                                asyncio.gather(*(SharedDNSResolver().resolve(host, port) for host in tuple(lookups))),
                                timeout=1,
                            )
                            self.assertEqual(received, [])
                            self.assertEqual((await send()).content, b"[]")
                            self.assertEqual(len(received), 1)
                    finally:
                        release.set()

        self.http.stop()
        async_to_sync(exercise)()

    @parameterized.expand(
        [("connect", 504), ("headers", 504), ("body", 504), ("disconnect", 503), ("compressed", 502), ("cancel", 0)]
    )
    def test_upstream_failures_close_and_release_capacity(self, phase: str, status: int) -> None:
        disconnected = Event()
        dispatched: list[str] = []
        expected_dispatches = int(phase != "connect")
        response_started = asyncio.Event()
        loop: asyncio.AbstractEventLoop

        def observe(*args: Any, **kwargs: Any) -> bool:
            observed = remember_observed_core_limit(*args, **kwargs)
            if phase == "cancel":
                loop.call_soon_threadsafe(response_started.set)
            return observed

        class Upstream(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                self.request.settimeout(3)
                dispatched.append(self.rfile.readline().decode())
                parse_headers(self.rfile)
                if phase == "connect" or len(dispatched) > 1:
                    self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]")
                elif phase == "disconnect":
                    return
                elif phase == "compressed":
                    body = gzip.compress(b" " * (2 * 1024 * 1024 + 1))
                    self.wfile.write(
                        f"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                else:
                    self.wfile.write(
                        b"HTTP/1.1 200 OK\r\nX-Wait: "
                        if phase == "headers"
                        else b"HTTP/1.1 200 OK\r\nX-RateLimit-Resource: core\r\nX-RateLimit-Limit: 5000\r\nContent-Length: 10\r\n\r\n["
                    )
                    self.request.settimeout(0.5)
                    try:
                        if self.request.recv(1) == b"":
                            disconnected.set()
                    except TimeoutError:
                        self.wfile.write(b"done\r\nContent-Length: 2\r\n\r\n[]" if phase == "headers" else b"]        ")

        original_connect = aiohttp.TCPConnector.connect

        async def stalled_connect(*args: Any, **kwargs: Any) -> Any:
            try:
                try:
                    await asyncio.wait_for(asyncio.Event().wait(), timeout=0.5)
                except TimeoutError:
                    return await original_connect(*args, **kwargs)
            finally:
                disconnected.set()

        async def cancel_request() -> None:
            nonlocal loop
            loop = asyncio.get_running_loop()
            task = asyncio.create_task(sync_to_async(self.send)())
            try:
                await asyncio.wait_for(response_started.wait(), timeout=3)
            finally:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.http.stop()
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Upstream) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with (
                    patch(
                        "posthog.egress.github.transport._API_URL",
                        f"http://127.0.0.1:{server.server_address[1]}",
                    ),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                        30 if phase in ("cancel", "compressed") else 0.1,
                    ),
                    patch("requests.utils.get_environ_proxies", return_value={}),
                    patch(
                        "products.tasks.backend.logic.services.agent_egress_github_read.remember_observed_core_limit",
                        side_effect=observe,
                    ),
                    patch.object(
                        aiohttp.ClientSession, "_get_netrc_auth", side_effect=AssertionError("netrc was read")
                    ),
                    patch("aiohttp.http_parser.ZLibDecompressor", side_effect=AssertionError("Body was decompressed")),
                ):

                    async def exercise() -> None:
                        if phase == "cancel":
                            await cancel_request()
                        else:
                            with (
                                patch.object(aiohttp.TCPConnector, "connect", stalled_connect)
                                if phase == "connect"
                                else nullcontext()
                            ):
                                result = await sync_to_async(self.send)()
                            self.assertEqual(result.status_code, status, result.content)
                            self.assertEqual(
                                result.json(),
                                {
                                    "detail": {
                                        "disconnect": "github_unavailable",
                                        "compressed": "github_invalid_response",
                                    }.get(phase, "github_timeout")
                                },
                            )
                        self.assertEqual(len(dispatched), expected_dispatches)
                        self.assertEqual(
                            get_observed_core_limit(str(self.installation_id)),
                            5000 if phase in ("body", "cancel") else None,
                        )
                        if phase not in ("disconnect", "compressed"):
                            self.assertTrue(await asyncio.to_thread(disconnected.wait, 3))
                        with patch(
                            "products.tasks.backend.logic.services.agent_egress_github_read.GITHUB_READ_DEADLINE_SECONDS",
                            30,
                        ):
                            self.assertEqual((await sync_to_async(self.send)()).status_code, 200)
                        self.assertEqual(len(dispatched), expected_dispatches + 1)

                    async_to_sync(exercise)()
            finally:
                server.shutdown()
                worker.join(timeout=3)

    def test_invalid_stored_grant_is_unavailable_without_dispatch(self) -> None:
        AgentEgressRegistration.objects.for_team(self.team.id).filter(execution_id=self.scope["execution_id"]).update(
            github_api_read_grant={"credentials": "invalid"}
        )
        result = self.send()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json(), {"detail": "github_unavailable"})
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand(
        [
            (operation, mismatch)
            for operation in ("pull_request_get", "pull_request_list")
            for mismatch in ("id", "name", "missing", "boolean")
        ]
    )
    def test_rejects_results_outside_the_pinned_repository(self, operation: str, mismatch: str) -> None:
        repo: dict[str, object] = {"id": 1, "full_name": "example/repo"}
        if mismatch == "id":
            repo["id"] = 2
        elif mismatch == "name":
            repo["full_name"] = "example/foreign"
        elif mismatch == "missing":
            repo.pop("id")
        else:
            repo["id"] = True
        item = {"number": 7, "url": f"{ROOT}/pulls/7", "base": {"repo": repo}}
        get = operation == "pull_request_get"
        self.mock_response(f"{ROOT}/pulls" + ("/7" if get else ""), payload=item if get else [item])
        result = self.send({**self.payload, "operation": operation, **({"pull_number": 7} if get else {})})
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.json(), {"detail": "github_repository_mismatch"})

    @parameterized.expand([("pull_request_search",), ("pull_request_files",), ("pull_request_reviews",)])
    def test_operations_without_repository_identity_do_not_dispatch(self, operation: str) -> None:
        parameters: dict[str, object] = (
            {"merged_after": "2026-01-01", "merged_before": "2026-01-02"}
            if operation == "pull_request_search"
            else {"pull_number": 7}
        )
        self.mock_response(
            "https://api.github.com/search/issues", payload={"items": [], "total_count": 0, "incomplete_results": False}
        )
        self.mock_response(f"{ROOT}/pulls/7/files", payload=[])
        self.mock_response(f"{ROOT}/pulls/7/reviews", payload=[])
        result = self.send({**self.payload, "operation": operation, **parameters})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json(), {"detail": "github_operation_unavailable"})
        self.assertEqual(len(self.sent_requests), 0)

    @parameterized.expand([(1, False), (100, True)])
    def test_pagination_reports_caps_without_following_links(self, page: int, incomplete: bool) -> None:
        payload = {**self.payload, "page": page, "per_page": 100}
        item = {
            "number": 7,
            "url": f"{ROOT}/pulls/7",
            "base": {"repo": {"id": 1, "full_name": "example/repo"}},
        }
        self.mock_response(
            f"{ROOT}/pulls", payload=[item] * 100, headers={"Link": '<https://example.com/next>; rel="next"'}
        )
        result = self.send(payload)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["incomplete"], incomplete)
        self.assertEqual(result.json()["next_page"], None if incomplete else 2)
        self.assertEqual(len(self.sent_requests), 1)

    @override_settings(GITHUB_EGRESS_HOURLY_BUDGET=1, GITHUB_EGRESS_PER_MINUTE_BUDGET=1)
    def test_installation_budget_is_shared_across_calls(self) -> None:
        self.mock_response(f"{ROOT}/pulls", payload=[])
        self.assertTrue(consume_github_installation_sync(self.installation_id, priority=Priority.BATCH, source="test"))
        result = self.send()
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.json(), {"detail": "github_budget_exhausted"})
        self.assertGreater(int(result["Retry-After"]), 0)
        self.assertEqual(len(self.sent_requests), 0)

    @override_settings(GITHUB_EGRESS_HOURLY_BUDGET=100, GITHUB_EGRESS_PER_MINUTE_BUDGET=200)
    def test_agent_allowance_preserves_shared_batch_capacity(self) -> None:
        self.mock_response(f"{ROOT}/pulls", payload=[])
        for _ in range(7):
            self.assertEqual(self.send().status_code, 200)
        with patch("posthog.egress.limiter.outbound.OutboundRateLimiter.pace_seconds", return_value=1200):
            result = self.send()
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.json(), {"detail": "github_agent_budget_exhausted"})
        self.assertEqual(result["Retry-After"], "1200")
        self.assertTrue(consume_github_installation_sync(self.installation_id, priority=Priority.BATCH, source="test"))
        self.assertEqual(len(self.sent_requests), 7)

    @override_settings(GITHUB_EGRESS_HOURLY_BUDGET=13500, GITHUB_EGRESS_PER_MINUTE_BUDGET=750)
    def test_successful_response_updates_installation_budget(self) -> None:
        installation_id = str(self.installation_id)
        self.assertIsNone(get_observed_core_limit(installation_id))
        self.mock_response(
            f"{ROOT}/pulls", payload=[], headers={"X-RateLimit-Resource": "core", "X-RateLimit-Limit": "5000"}
        )
        self.assertEqual(self.send().status_code, 200)
        self.assertEqual(get_observed_core_limit(installation_id), 5000)
        self.assertEqual(resolve_policy(github_installation_key(installation_id)).limits, ((250, 60.0), (4500, 3600.0)))

    def test_execution_budget_survives_token_changes_and_precedes_grant_reads(self) -> None:
        for page in range(1, 61):
            result = self.send({**self.payload, "repository": "example/foreign", "page": page})
            self.assertEqual(result.status_code, 404, result.content)
        AgentEgressRegistration.objects.for_team(self.team.id).filter(execution_id=self.scope["execution_id"]).update(
            github_api_read_grant={"credentials": "invalid"}
        )
        limited = self.send()
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "1")
        other_execution = str(uuid4())
        body = json.dumps(self.payload).encode()
        other = self.client.post(
            self.url.replace(str(self.scope["execution_id"]), other_execution),
            body,
            content_type="application/json",
            secure=True,
            headers=self.signed(body, execution_id=other_execution),
        )
        self.assertEqual(other.status_code, 404)
        with time_machine.travel(timezone.now() + timedelta(seconds=1), tick=False):
            self.assertEqual([self.send().status_code for _ in range(3)], [503, 503, 429])
        self.assertEqual(len(self.sent_requests), 0)

    def test_execution_budget_fails_closed_when_redis_is_unavailable(self) -> None:
        server = FakeServer()
        server.connected = False
        with patch("posthog.token_bucket.get_client", return_value=FakeRedis(server=server)):
            result = self.send()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json(), {"detail": "github_unavailable"})
        self.assertEqual(len(self.sent_requests), 0)
