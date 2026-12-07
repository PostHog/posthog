import io
import os
import json
import math
import time
import tarfile
import datetime
import tempfile
import threading
import urllib.error
import email.message
import urllib.request
from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, Mock, patch

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from parameterized import parameterized

from posthog.hogql import ast
from posthog.hogql.database.database import current_credential_denied_scopes
from posthog.hogql.parser import parse_select

from posthog import redis
from posthog.clickhouse.client.execute_async import QueryNotFoundError
from posthog.constants import AvailableFeature
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.scoping import team_scope
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.utils import UUIDT, generate_random_token_personal, hash_key_value
from posthog.uuidt import uuid7

from products.access_control.backend.models.access_control import AccessControl
from products.notebooks.backend import sql_v2_concurrency
from products.notebooks.backend.kernel_package import kernel_package_bytes_and_hash
from products.notebooks.backend.kernel_runtime import KernelRuntimeService, _KernelHandle
from products.notebooks.backend.models import KernelRuntime, Notebook, NotebookNodeRun, NotebookRun
from products.notebooks.backend.sandbox.kernel import (
    auth as kernel_auth,
    envelope as kernel_envelope,
    runner as kernel_runner,
)
from products.notebooks.backend.sandbox.kernel.data_plane import (
    DataPlaneError,
    DataPlaneInterrupted,
    decode_arrow_stream,
)
from products.notebooks.backend.sql_v2 import (
    RESULT_CACHE_ROWS,
    DataPlaneClaims,
    SQLV2KernelNotRunning,
    SQLV2PageError,
    build_callback_url,
    dispatch_sql_v2_run,
    ensure_sql_v2_server,
    fetch_sql_v2_page,
    kernel_server_secret,
    mint_callback_token,
    mint_command_token,
    mint_data_plane_token,
    sql_v2_page_lock_key,
    verify_data_plane_token,
)
from products.notebooks.backend.sql_v2_callback import MAX_ENVELOPE_BYTES
from products.notebooks.backend.sql_v2_data_plane import _rows_to_arrow_bytes
from products.notebooks.backend.sql_v2_direct import (
    apply_page_bounds,
    apply_raw_page_bounds,
    notebook_direct_query_id,
    sync_direct_run,
)
from products.notebooks.backend.sql_v2_dispatch import NodeRunRequest, dispatch_node_run
from products.notebooks.backend.sql_v2_runs import finish_node_run, touch_run_progress
from products.notebooks.backend.temporal.notebook_run import NotebookRunCellInput, dispatch_notebook_cell_activity
from products.notebooks.backend.temporal.sql_v2 import (
    SQLV2RunInput,
    dispatch_sql_v2_run_activity,
    mark_sql_v2_run_failed_activity,
)
from products.notebooks.backend.test.access_helpers import set_tracing_access
from products.tasks.backend.facade.sandbox import SandboxStatus

_TRACE_STATUS = SimpleNamespace(
    complete=True,
    error=False,
    error_message=None,
    labels=["read-scopes-recorded", "read-scope:tracing"],
    results={"columns": ["name"], "types": [["name", "String"]], "results": [["GET /api"]]},
)


def _restrict_query_access(test: APIBaseTest) -> None:
    # Demote from owner (owner bypasses access control) to member, turn on the ACCESS_CONTROL
    # feature, and write an explicit query "none" row so the user falls below query-read.
    test.organization.available_product_features = [
        {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
    ]
    test.organization.save(update_fields=["available_product_features"])
    test.organization_membership.level = OrganizationMembership.Level.MEMBER
    test.organization_membership.save(update_fields=["level"])
    AccessControl.objects.create(
        team=test.team,
        resource="query",
        resource_id=None,
        organization_member=test.organization_membership,
        access_level="none",
    )
    cache.clear()


class TestSQLV2BackendBaseURL(SimpleTestCase):
    @parameterized.expand(
        [
            ("explicit_override", "https://tunnel.example.dev/", True, "https://tunnel.example.dev"),
            ("dev_fallback", None, True, "http://host.docker.internal:8000"),
            ("prod_fallback", None, False, "https://us.posthog.com"),
        ]
    )
    def test_callback_url_base(self, _name: str, sandbox_api_url: str | None, debug: bool, expected_base: str) -> None:
        with override_settings(SANDBOX_API_URL=sandbox_api_url, DEBUG=debug, SITE_URL="https://us.posthog.com"):
            assert build_callback_url("run-1") == f"{expected_base}/internal/notebooks/runs/run-1/result/"


class TestSQLV2ApplyPageBounds(SimpleTestCase):
    def test_naked_scan_is_bounded_in_place_not_wrapped(self) -> None:
        # The fix: a query with no LIMIT of its own gets the window on its own SELECT so
        # ClickHouse pushes it into an aggregated view instead of scanning the whole table.
        parsed = parse_select(apply_page_bounds("select * from persons", limit=301, offset=0))
        assert isinstance(parsed, ast.SelectQuery)
        assert isinstance(parsed.limit, ast.Constant) and parsed.limit.value == 301
        assert parsed.select_from is not None and isinstance(parsed.select_from.table, ast.Field)

    def test_bounding_keeps_the_exact_query_text(self) -> None:
        # Bounding appends to the source, never re-prints the AST, because re-printing drops
        # table-function args (numbers(50001) -> numbers), which then fails on ClickHouse.
        out = apply_page_bounds("select number from numbers(50001)", limit=301, offset=0)
        assert "numbers(50001)" in out
        bounded_limit = parse_select(out).limit
        assert isinstance(bounded_limit, ast.Constant) and bounded_limit.value == 301

    @parameterized.expand(
        [
            ("naked_append_path", "select * from persons;"),
            ("own_limit_wrapper_path", "select * from persons limit 5;"),
            ("set_query_wrapper_path", "select 1 union all select 2;"),
        ]
    )
    def test_trailing_semicolon_is_stripped_so_the_bound_stays_valid(self, _name: str, query: str) -> None:
        # A trailing ';' parses fine but breaks once a LIMIT is appended or the query is wrapped
        # as a subquery. The top-level strip normalizes it for both lanes, so the bounded result
        # re-parses cleanly instead of failing downstream as `...;\nlimit 301`.
        parsed = parse_select(apply_page_bounds(query, limit=301, offset=0))
        assert isinstance(parsed, ast.SelectQuery)
        assert isinstance(parsed.limit, ast.Constant) and parsed.limit.value == 301

    @parameterized.expand(
        [
            ("own_limit_already_pushes_down_via_wrapper", "select * from persons limit 5", 301, 0),
            ("own_offset_must_not_be_clobbered", "select * from persons offset 10", 301, 0),
            ("paged_offset_needs_result_set_pagination", "select * from persons", 301, 50),
            ("set_query_has_no_single_outer_limit", "select 1 union all select 2", 301, 0),
        ]
    )
    def test_other_shapes_fall_back_to_a_valid_wrapped_bound(
        self, _name: str, query: str, limit: int, offset: int
    ) -> None:
        parsed = parse_select(apply_page_bounds(query, limit=limit, offset=offset))
        assert isinstance(parsed, ast.SelectQuery)
        # Wrapped: the original query becomes a subquery under the outer window bound.
        assert parsed.select_from is not None
        assert isinstance(parsed.select_from.table, ast.SelectQuery | ast.SelectSetQuery)
        assert isinstance(parsed.limit, ast.Constant) and parsed.limit.value == limit

    @parameterized.expand(
        [
            ("plain", "select * from credit.billing_credits"),
            ("trailing_semicolon", "select * from credit.billing_credits;"),
        ]
    )
    def test_raw_bounding_wraps_with_an_alias(self, _name: str, query: str) -> None:
        # Raw SQL is the connection's dialect, so it can't be parsed to find a pushdown spot —
        # it is always wrapped. The derived table needs an alias or Postgres and MySQL reject it,
        # and a trailing ';' would end the statement before the bound.
        out = apply_raw_page_bounds(query, limit=301, offset=0)
        assert (
            out == "select * from (select * from credit.billing_credits\n) as posthog_notebook_page limit 301 offset 0"
        )

    @parameterized.expand(
        [
            ("explain", "explain select 1"),
            ("uppercase", "EXPLAIN ANALYZE select 1"),
            ("show", "show search_path"),
            ("behind_a_comment", "-- why is this slow\nexplain select 1"),
        ]
    )
    def test_raw_bounding_leaves_unnestable_statements_alone(self, _name: str, query: str) -> None:
        # Postgres admits EXPLAIN/SHOW in raw mode (only MySQL restricts raw SQL to SELECT), and
        # neither is valid inside a derived table. Wrapping them turns a query that works in the
        # SQL editor into a syntax error, so they reach the engine as written.
        assert apply_raw_page_bounds(query, limit=301, offset=0) == query

    def test_raw_bounding_still_wraps_a_select_behind_a_comment(self) -> None:
        # The leading-keyword check skips comments, so it must not mistake a commented SELECT
        # for something unnestable and ship an unbounded scan into the result store.
        out = apply_raw_page_bounds("-- daily totals\nselect * from users", limit=301, offset=0)
        assert out.startswith("select * from (-- daily totals\nselect * from users")
        assert out.endswith(") as posthog_notebook_page limit 301 offset 0")

    def test_terminator_is_stripped_even_behind_a_trailing_comment(self) -> None:
        # `select 1; -- note` is a single statement to sqlparse, so it passes the engine's
        # single-statement guard and lands here with the ';' mid-string. Wrapping that as a
        # derived table is a hard syntax error on Postgres and MySQL. The comment stays put.
        out = apply_raw_page_bounds("select * from users; -- daily totals", limit=301, offset=0)
        assert ";" not in out.split(") as posthog_notebook_page")[0]
        assert (
            out == "select * from (select * from users -- daily totals\n) as posthog_notebook_page limit 301 offset 0"
        )


class TestSQLV2Callback(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbcb123")
        with team_scope(self.team.id):
            self.node_run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                user=self.user,
                node_id="node-1",
                status=NotebookNodeRun.Status.RUNNING,
            )
        self.url = f"/internal/notebooks/runs/{self.node_run.id}/result/"
        self.envelope = {
            "status": "ok",
            "columns": ["count"],
            "row_count": 1,
            "first_page": [[42]],
            "result_id": str(self.node_run.id),
        }

    def _post(self, token: str, envelope=None):
        return self.client.post(
            self.url,
            data=json.dumps({"envelope": envelope if envelope is not None else self.envelope}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def _reload_run(self) -> NotebookNodeRun:
        return NotebookNodeRun.objects.for_team(self.team.id).get(id=self.node_run.id)

    def test_valid_token_stores_result(self):
        token = mint_callback_token(str(self.node_run.id), self.team.id)
        response = self._post(token)
        self.assertEqual(response.status_code, 200)
        run = self._reload_run()
        self.assertEqual(run.status, NotebookNodeRun.Status.DONE)
        self.assertEqual(run.envelope["first_page"], [[42]])
        self.assertEqual(str(run.result_id), str(self.node_run.id))

    def test_interrupted_envelope_marks_run_interrupted(self):
        # A user-requested stop must not surface as a red FAILED run, and the captured
        # output must be stored for the UI to show.
        token = mint_callback_token(str(self.node_run.id), self.team.id)
        response = self._post(
            token, envelope={"status": "interrupted", "stdout": "partial output", "error": "Run interrupted."}
        )
        self.assertEqual(response.status_code, 200)
        run = self._reload_run()
        self.assertEqual(run.status, NotebookNodeRun.Status.INTERRUPTED)
        self.assertEqual(run.envelope["stdout"], "partial output")
        self.assertEqual(run.error, "Run interrupted.")

    def test_redelivery_is_idempotent(self):
        token = mint_callback_token(str(self.node_run.id), self.team.id)
        self._post(token)
        self._post(token)
        count = NotebookNodeRun.objects.for_team(self.team.id).filter(id=self.node_run.id).count()
        self.assertEqual(count, 1)
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.DONE)

    @parameterized.expand(
        [
            ("missing_token", None, 401),
            ("garbage_token", "not-a-real-token", 401),
        ]
    )
    def test_rejects_bad_auth(self, _name, token, expected_status):
        if token is None:
            response = self.client.post(
                self.url, data=json.dumps({"envelope": self.envelope}), content_type="application/json"
            )
        else:
            response = self._post(token)
        self.assertEqual(response.status_code, expected_status)
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    def test_token_for_other_run_is_forbidden(self):
        token = mint_callback_token("00000000-0000-0000-0000-0000000000ff", self.team.id)
        response = self._post(token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    def test_oversized_envelope_is_rejected(self):
        token = mint_callback_token(str(self.node_run.id), self.team.id)
        response = self._post(token, envelope={**self.envelope, "stdout": "x" * (MAX_ENVELOPE_BYTES + 1)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    def _create_runtime(self, status: str, user: User | None = None) -> KernelRuntime:
        return KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=user or self.user,
            status=status,
            backend=KernelRuntime.Backend.DOCKER,
        )

    def test_frame_snapshot_never_lands_on_another_users_kernel(self):
        # Kernels are per user, so collaborators on one notebook each have their own. A snapshot
        # filed by runtime id alone would write this user's frame names onto a teammate's kernel
        # row, surfacing them in that teammate's schema browser.
        collaborator = User.objects.create_and_join(self.organization, "other@posthog.com", None)
        theirs = self._create_runtime(KernelRuntime.Status.RUNNING, user=collaborator)
        with team_scope(self.team.id):
            self.node_run.kernel_runtime_id = theirs.id
            self.node_run.save(update_fields=["kernel_runtime_id"])

        token = mint_callback_token(str(self.node_run.id), self.team.id, str(theirs.id))
        response = self._post(
            token,
            envelope={
                **self.envelope,
                "frames": [{"name": "secret_df", "kind": "frame", "columns": [], "row_count": 1}],
            },
        )

        self.assertEqual(response.status_code, 200)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.frames)

    def test_frame_snapshot_lands_on_the_kernel_that_ran_it(self):
        # A snapshot describes one kernel's state, so it must follow the run's dispatch-time
        # kernel. Resolving "the notebook's current kernel" at callback time instead would let a
        # kernel that died mid-run overwrite the frames of the live one that replaced it.
        ran_on = self._create_runtime(KernelRuntime.Status.STOPPED)
        replaced_by = self._create_runtime(KernelRuntime.Status.RUNNING)
        with team_scope(self.team.id):
            self.node_run.kernel_runtime_id = ran_on.id
            self.node_run.save(update_fields=["kernel_runtime_id"])
        frames = [{"name": "sql_df", "kind": "frame", "columns": [["a", "BIGINT"]], "row_count": 3}]

        token = mint_callback_token(str(self.node_run.id), self.team.id, str(ran_on.id))
        response = self._post(token, envelope={**self.envelope, "frames": frames})

        self.assertEqual(response.status_code, 200)
        ran_on.refresh_from_db()
        replaced_by.refresh_from_db()
        self.assertEqual(ran_on.frames, frames)
        self.assertIsNone(replaced_by.frames)

    def test_a_late_callback_cannot_overwrite_a_newer_snapshot(self):
        # The kernel runs cells one at a time, but their callbacks land on separate web workers
        # and can arrive out of order. Without a guard the slow older one wins, leaving frames
        # it has since dropped on show until some later run happens to refresh them.
        ran_on = self._create_runtime(KernelRuntime.Status.RUNNING)
        with team_scope(self.team.id):
            older = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                user=self.user,
                node_id="n-old",
                status=NotebookNodeRun.Status.RUNNING,
                kernel_runtime_id=ran_on.id,
            )
            newer = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                user=self.user,
                node_id="n-new",
                status=NotebookNodeRun.Status.RUNNING,
                kernel_runtime_id=ran_on.id,
            )
        fresh = [{"name": "after", "kind": "frame", "columns": [], "row_count": 1}]
        stale = [{"name": "before", "kind": "frame", "columns": [], "row_count": 1}]

        # Newer run's callback lands first, then the older one's arrives late.
        for run, frames in ((newer, fresh), (older, stale)):
            response = self.client.post(
                f"/internal/notebooks/runs/{run.id}/result/",
                data=json.dumps({"envelope": {**self.envelope, "frames": frames}}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {mint_callback_token(str(run.id), self.team.id, str(ran_on.id))}",
            )
            self.assertEqual(response.status_code, 200)

        ran_on.refresh_from_db()
        self.assertEqual(ran_on.frames, fresh)

    def test_hogql_envelope_leaves_the_previous_snapshot_standing(self):
        # A hogql run never enters the kernel, so it reports no frames and must not be read as
        # "the kernel now has none" — that would blank the browser on every SQL run.
        ran_on = self._create_runtime(KernelRuntime.Status.RUNNING)
        existing = [{"name": "sql_df", "kind": "frame", "columns": [["a", "BIGINT"]], "row_count": 3}]
        ran_on.frames = existing
        ran_on.save(update_fields=["frames"])
        with team_scope(self.team.id):
            self.node_run.kernel_runtime_id = ran_on.id
            self.node_run.save(update_fields=["kernel_runtime_id"])

        token = mint_callback_token(str(self.node_run.id), self.team.id)
        response = self._post(token)

        self.assertEqual(response.status_code, 200)
        ran_on.refresh_from_db()
        self.assertEqual(ran_on.frames, existing)

    def test_unknown_run_returns_404(self):
        other_id = "00000000-0000-0000-0000-000000000000"
        token = mint_callback_token(other_id, self.team.id)
        response = self.client.post(
            f"/internal/notebooks/runs/{other_id}/result/",
            data=json.dumps({"envelope": self.envelope}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 404)


class TestSQLV2Run(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbrun01")
        self.run_url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/run/"

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_sql_run_takes_the_direct_lane_not_the_sandbox(self, mock_enqueue, mock_start):
        # A pure-SQL run must never require a sandbox: no Temporal workflow, no kernel.
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(response.status_code, 200)
        run_id = response.json()["run_id"]
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=run_id)
        self.assertEqual(run.status, NotebookNodeRun.Status.RUNNING)
        # The direct result poll and any future re-query read the run's stored code.
        self.assertEqual(run.code, "select 1")
        mock_enqueue.assert_called_once()
        self.assertEqual(str(mock_enqueue.call_args.args[2].id), run_id)
        mock_start.assert_not_called()
        self.assertFalse(KernelRuntime.objects.filter(team=self.team).exists())

    @parameterized.expand(
        [
            ("running", "self", True),
            ("done", "self", True),
            ("failed", "self", False),
            ("interrupted", "self", False),
            ("running", "collaborator", False),
            ("done", "collaborator", False),
            ("running", "unknown", False),
            ("done", "unknown", False),
            ("done", "token", False),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_reuses_only_matching_active_or_completed_run(
        self, status: str, principal: str, should_reuse: bool, enqueue: Mock
    ) -> None:
        owner = self.user if principal == "self" else None
        if principal == "collaborator":
            owner = User.objects.create_and_join(self.organization, "collaborator@example.com", None)
        with team_scope(self.team.id):
            saved = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                user=owner,
                node_id="n1",
                code="select 1",
                node_type="hogql",
                status=status,
            )
        with patch(
            "products.notebooks.backend.presentation.views.notebook.NotebookViewSet._current_user",
            return_value=None if principal == "token" else self.user,
        ):
            response = self.client.post(
                self.run_url, data={"node_id": "n1", "code": "select 1", "reuse_results": True}, format="json"
            )
        assert response.status_code == 200
        assert (response.json()["run_id"] == str(saved.id)) is should_reuse
        assert enqueue.call_count == (0 if should_reuse else 1)
        if not should_reuse:
            assert enqueue.call_args.args[1] == (None if principal == "token" else self.user)

    def _age_slot(self, run_id: str) -> None:
        """Backdate a held slot so it reads as old enough to have been abandoned.

        The set's score is the member's expiry, so moving it earlier ages the member.
        """
        key = sql_v2_concurrency._notebook_key(self.team.id, self.notebook.short_id)
        client = redis.get_client()
        client.zadd(key, {run_id: time.time() + sql_v2_concurrency._NOTEBOOK_SLOT_TTL_SECONDS - 7200})

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_one_run_at_a_time_per_notebook(self, _mock_enqueue, _mock_start):
        # The editor has always shown one run at a time per notebook, but that rule was kea
        # state in one browser tab. An API caller — which is what the MCP cell tools are — could
        # dispatch as many as it liked, and each SQL run is a real ClickHouse query.
        first = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(first.status_code, 200)

        # 409, not 429: the MCP client retries every 429 with backoff and then replaces the
        # body with its own rate-limit message, so a 429 would hide this detail from an agent.
        second = self.client.post(self.run_url, data={"node_id": "n2", "code": "select 2"}, format="json")
        self.assertEqual(second.status_code, 409, second.content)
        self.assertIn("already has a cell running", second.json()["detail"])
        # A refused dispatch must write nothing: an agent retrying into a full ceiling would
        # otherwise leave a row per attempt on the table that grows fastest.
        self.assertEqual(NotebookNodeRun.objects.for_team(self.team.id).filter(node_id="n2").count(), 0)

        # Finishing the first run hands the slot back. Without this the notebook would stay
        # blocked until the slot's TTL, which is far worse than the problem being fixed.
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=first.json()["run_id"])
        finish_node_run(run, NotebookNodeRun.Status.DONE, error=None)

        third = self.client.post(self.run_url, data={"node_id": "n2", "code": "select 2"}, format="json")
        self.assertEqual(third.status_code, 200, third.content)

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_slot_left_behind_by_an_abandoned_run_does_not_block_the_notebook(self, _mock_enqueue, _mock_start):
        # Both release sites need a client still watching, so an agent that dispatches a cell
        # and walks away leaves the slot held. Without recovery the notebook would refuse every
        # later cell until the slot's TTL, which is hours. The run rows are the truth.
        first = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(first.status_code, 200)
        # The run ends without anything releasing the slot, exactly as a lost client leaves it.
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=first.json()["run_id"]).update(
            status=NotebookNodeRun.Status.DONE
        )
        self._age_slot(first.json()["run_id"])

        second = self.client.post(self.run_url, data={"node_id": "n2", "code": "select 2"}, format="json")
        self.assertEqual(second.status_code, 200, second.content)

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_slot_taken_moments_ago_is_not_mistaken_for_a_leak(self, _mock_enqueue, _mock_start):
        # The race three reviewers found: the run row is written after the slot is taken, so a
        # dispatch arriving in that gap sees a held slot with no row behind it. Reading that as
        # a leak would clear a live slot and admit a second run — losing the ceiling in exactly
        # the parallel-dispatch case it exists for. A fresh slot is trusted on its age alone.
        first = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(first.status_code, 200)
        # Stand in for the gap: the slot is held and no RUNNING row backs it.
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=first.json()["run_id"]).update(
            status=NotebookNodeRun.Status.DONE
        )

        second = self.client.post(self.run_url, data={"node_id": "n2", "code": "select 2"}, format="json")
        self.assertEqual(second.status_code, 409, second.content)

    def test_a_second_reclaimer_cannot_wipe_the_slot_the_first_just_took(self) -> None:
        # The interleave that used to break the ceiling. Two callers both see the same stale
        # member S and both decide it is dead. A retires S and takes the slot; B, still holding
        # its own view of S, then tries to retire it too. Clearing the whole key at that point
        # removed A's brand-new member and let B in as well, so a ceiling of one ran two cells.
        limiter = sql_v2_concurrency._get_notebook_limiter()
        key = sql_v2_concurrency._notebook_key(self.team.id, "racenb")
        client = redis.get_client()
        client.delete(key)
        stale_score = time.time() + sql_v2_concurrency._NOTEBOOK_SLOT_TTL_SECONDS - 7200
        client.zadd(key, {"stale-holder": stale_score})

        # A retires the dead holder and claims the slot.
        self.assertTrue(sql_v2_concurrency._evict_if_unchanged(limiter, key, "stale-holder", stale_score))
        client.zadd(key, {"caller-a": time.time() + sql_v2_concurrency._NOTEBOOK_SLOT_TTL_SECONDS})

        # B acts on the view it took before A moved. It must not disturb the live holder.
        self.assertFalse(sql_v2_concurrency._evict_if_unchanged(limiter, key, "stale-holder", stale_score))
        self.assertEqual(client.zrange(key, 0, -1), [b"caller-a"])

    def test_a_reclaim_cannot_evict_a_member_that_changed_underneath_it(self) -> None:
        # The same guarantee stated the other way: a score read before the holder renewed, or
        # before a new dispatch replaced it, must not authorise removing what is there now.
        limiter = sql_v2_concurrency._get_notebook_limiter()
        key = sql_v2_concurrency._notebook_key(self.team.id, "renewnb")
        client = redis.get_client()
        client.delete(key)
        observed_score = time.time() + 100
        client.zadd(key, {"holder": observed_score})
        # The holder renews, or another dispatch takes the slot, after the score was read.
        client.zadd(key, {"holder": observed_score + 500})

        self.assertFalse(sql_v2_concurrency._evict_if_unchanged(limiter, key, "holder", observed_score))
        self.assertEqual(client.zrange(key, 0, -1), [b"holder"])

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_working_run_keeps_its_slot_from_expiring(self, _mock_enqueue, _mock_start):
        # No fixed TTL outlasts a working run: a python cell materializes one input per upstream
        # node, in sequence, each with its own deadline. If the slot lapses underneath it, the
        # team ceiling stops being "ten at once" and becomes "ten every TTL", which a caller can
        # ride to hold an unbounded number. Every data-plane fetch has to push the expiry out.
        first = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(first.status_code, 200)
        run_id = first.json()["run_id"]
        team_key = sql_v2_concurrency._team_key(self.team.id)
        client = redis.get_client()
        # Wind the slot to the edge of expiry, as a long-running cell would.
        client.zadd(team_key, {run_id: time.time() + 5})

        touch_run_progress(self.team.id, self.notebook.short_id, run_id)

        renewed = dict(client.zrange(team_key, 0, -1, withscores=True))[run_id.encode()]
        self.assertGreater(renewed, time.time() + sql_v2_concurrency._TEAM_SLOT_TTL_SECONDS - 60)

    def test_progress_never_resurrects_a_released_slot(self) -> None:
        # A fetch can land after the run finished and its slot was handed back. Re-adding the
        # member there would hold team capacity until the TTL for a run that is already over.
        team_key = sql_v2_concurrency._team_key(self.team.id)
        client = redis.get_client()
        client.delete(team_key)

        touch_run_progress(self.team.id, self.notebook.short_id, "a-run-that-holds-nothing")

        self.assertEqual(client.zrange(team_key, 0, -1), [])

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    @time_machine.travel("2026-07-01T00:00:00Z", tick=False)
    def test_a_run_abandoned_in_running_stops_blocking_its_notebook(
        self, _mock_enqueue: Mock, _mock_start: Mock
    ) -> None:
        # A direct (hogql) run only turns terminal when a client polls it, and nothing sweeps
        # one server-side. Left RUNNING for good, it would block its notebook for good — a
        # permanent outage rather than a wait — so a row past every watchdog budget must stop
        # counting as in flight.
        first = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(first.status_code, 200)
        run_id = first.json()["run_id"]
        # Still RUNNING, but last touched long past every lane's budget.
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=run_id).update(
            updated_at=timezone.now() - timedelta(hours=2)
        )
        self._age_slot(run_id)

        second = self.client.post(self.run_url, data={"node_id": "n2", "code": "select 2"}, format="json")
        self.assertEqual(second.status_code, 200, second.content)

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_busy_notebook_does_not_block_another_notebook(self, _mock_enqueue, _mock_start):
        # The ceiling is keyed per notebook, so one busy notebook must not stop the rest. If the
        # per-notebook limiter used the team key by mistake, the team ceiling would effectively
        # be 1 and this would fail.
        self.assertEqual(
            self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json").status_code, 200
        )
        other = Notebook.objects.create(team=self.team, short_id="nbrun02")
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{other.short_id}/sql_v2/run/",
            data={"node_id": "n1", "code": "select 1"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)

    @patch("products.notebooks.backend.sql_v2_direct.enqueue_process_query_task")
    def test_direct_enqueue_threads_user_and_private_query_id(self, mock_enqueue):
        # user_id drives HogQL/warehouse access control downstream (a userless run fails
        # closed). The query_id must be the private derived id, never the client-visible
        # run_id — using the run_id would expose a run's rows through the generic query
        # endpoint and let a colliding client_query_id poison them.
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(response.status_code, 200)
        run_id = response.json()["run_id"]
        kwargs = mock_enqueue.call_args.kwargs
        self.assertEqual(kwargs["user_id"], self.user.id)
        self.assertNotEqual(kwargs["query_id"], run_id)
        self.assertEqual(kwargs["query_id"], notebook_direct_query_id(run_id))
        self.assertTrue(kwargs["refresh_requested"])
        # The run's code is enqueued bounded to the prefetch window, so an unbounded scan
        # never ships without a LIMIT (the direct lane's only cap before the FE pages).
        enqueued_limit = parse_select(kwargs["query_json"]["query"]).limit
        assert isinstance(enqueued_limit, ast.Constant)
        self.assertEqual(enqueued_limit.value, RESULT_CACHE_ROWS + 1)

    @patch("products.notebooks.backend.sql_v2_direct.get_query_status", side_effect=QueryNotFoundError())
    def test_a_query_status_under_the_run_id_cannot_poison_the_run(self, mock_status):
        # The vuln being closed: a collaborator enqueues a query with client_query_id =
        # run_id, then polls while the run is RUNNING. The poll must look up the private
        # derived id, not the run_id, so the attacker's rows are never adopted.
        with team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team, notebook=self.notebook, node_id="n1", status=NotebookNodeRun.Status.RUNNING
            )
        sync_direct_run(run)
        self.assertEqual(mock_status.call_args.kwargs["query_id"], notebook_direct_query_id(str(run.id)))
        self.assertNotEqual(mock_status.call_args.kwargs["query_id"], str(run.id))

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_sql_run_completes_direct_with_no_kernel(self, mock_start):
        # End to end through the real async query manager (inline in tests): run a SQL
        # node with no kernel anywhere, then poll the result to completion.
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1 as a"}, format="json")
        self.assertEqual(response.status_code, 200)
        run_id = response.json()["run_id"]

        result_url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run_id}/"
        body = self.client.get(result_url).json()
        self.assertEqual(body["status"], NotebookNodeRun.Status.DONE)
        envelope = body["result"]
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["columns"], ["a"])
        self.assertEqual(envelope["first_page"], [[1]])
        self.assertEqual(envelope["row_count"], 1)
        self.assertFalse(envelope["has_more"])
        self.assertTrue(envelope["result_id"])
        # The full capped row set rides the poll for client-side paging, on repeat polls too.
        self.assertEqual(body["rows"], [[1]])
        self.assertEqual(self.client.get(result_url).json()["rows"], [[1]])

        mock_start.assert_not_called()
        self.assertFalse(KernelRuntime.objects.filter(team=self.team).exists())

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_query_restricted_member_cannot_run(self, mock_start):
        # A notebook editor whose query access is denied must not execute HogQL through the node.
        _restrict_query_access(self)
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(response.status_code, 403)
        mock_start.assert_not_called()
        self.assertFalse(NotebookNodeRun.objects.for_team(self.team.id).exists())

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_blank_code_is_rejected_before_dispatch(self, mock_start):
        # A stale-attribute FE bug once sent empty code all the way into the sandbox; fail fast here instead.
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": ""}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(NotebookNodeRun.objects.for_team(self.team.id).filter(notebook=self.notebook).count(), 0)
        mock_start.assert_not_called()

    def _record_done_run(self, node_id: str, code: str) -> None:
        with team_scope(self.team.id):
            NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id=node_id,
                code=code,
                status=NotebookNodeRun.Status.DONE,
            )

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_run_inlines_referenced_nodes_last_run_query_as_ctes(self, mock_enqueue):
        # The direct lane executes run.code verbatim, so the stored query must already carry
        # the referenced definitions as CTEs — and it must be each node's last run, not its live text.
        self._record_done_run("node-df1", "select id from events")
        self._record_done_run("node-df2", "select id from persons")
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "join-node",
                "code": "select * from df1 join df2 on df1.id = df2.id",
                "refs": {"df1": {"node_id": "node-df1"}, "df2": {"node_id": "node-df2"}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertIn("WITH df1 AS (SELECT id FROM events)", run.code)
        self.assertIn("df2 AS (SELECT id FROM persons)", run.code)
        mock_enqueue.assert_called_once()

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_run_uses_the_latest_done_run_of_a_referenced_node(self, _mock_enqueue):
        # An edited-then-rerun upstream: only its most recent run should be inlined.
        with time_machine.travel("2026-07-04T00:00:00Z", tick=False):
            self._record_done_run("node-df1", "select 1 as old_col")
        with time_machine.travel("2026-07-04T00:01:00Z", tick=False):
            self._record_done_run("node-df1", "select 2 as new_col")
        response = self.client.post(
            self.run_url,
            data={"node_id": "c", "code": "select * from df1", "refs": {"df1": {"node_id": "node-df1"}}},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertIn("new_col", run.code)
        self.assertNotIn("old_col", run.code)

    @parameterized.expand(
        [
            ("sql_consumer", "hogql", "select * from sql_df", NotebookNodeRun.NodeType.DUCKDB),
            ("python_consumer", "python", "print(sql_df)", NotebookNodeRun.NodeType.PYTHON),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_ref_whose_latest_run_was_duckdb_reads_it_as_a_kernel_frame(
        self, _name, consumer_node_type, code, expected_node_type, mock_start
    ):
        # A SQL node's runs can alternate engines; a duckdb run's code is raw SQL naming kernel
        # frames, so inlining it as a CTE would ship it to ClickHouse, and the stale older hogql
        # run must not be used either. But the run did happen: a duckdb run binds its result into
        # the kernel namespace under its dataframe name, so downstream cells read it as a local
        # frame instead of being told the node never ran.
        with time_machine.travel("2026-07-04T00:00:00Z", tick=False):
            self._record_done_run("node-c", "select id from events")
        with time_machine.travel("2026-07-04T00:01:00Z", tick=False):
            with team_scope(self.team.id):
                NotebookNodeRun.objects.create(
                    team=self.team,
                    notebook=self.notebook,
                    node_id="node-c",
                    code="select * from df2 join new_events on true",
                    node_type=NotebookNodeRun.NodeType.DUCKDB,
                    status=NotebookNodeRun.Status.DONE,
                )
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "d",
                "code": code,
                "node_type": consumer_node_type,
                "refs": {"sql_df": {"node_id": "node-c"}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(run.node_type, expected_node_type)
        self.assertEqual(run.code, code)  # never CTE-rewritten: the upstream result is a frame
        dispatched = mock_start.call_args.args[0]
        self.assertEqual([(i["name"], i["kind"]) for i in dispatched.inputs], [("sql_df", "local")])

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_hogql_typo_with_refs_present_is_a_400_not_a_500(self, mock_start):
        # With refs present the user's code is parsed at dispatch, so a plain typo raises
        # ExposedHogQLError there — it must surface as a bad request, not a server error.
        self._record_done_run("node-df1", "select id from events")
        response = self.client.post(
            self.run_url,
            data={"node_id": "c", "code": "selec 1", "refs": {"df1": {"node_id": "node-df1"}}},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        mock_start.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_run_rejects_referencing_a_never_run_node(self, mock_start):
        response = self.client.post(
            self.run_url,
            data={"node_id": "c", "code": "select * from df1", "refs": {"df1": {"node_id": "node-df1"}}},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(NotebookNodeRun.objects.for_team(self.team.id).filter(node_id="c").count(), 0)
        mock_start.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_python_node_dispatches_with_materialization_inputs(self, mock_start):
        # A python node keeps its code verbatim and ships the frames it reads as materialization inputs.
        self._record_done_run("node-df1", "select id from events")
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "py",
                "node_type": "python",
                "code": "df1.head()",
                "output_name": "result",
                "refs": {"df1": {"node_id": "node-df1"}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(run.code, "df1.head()")  # python code stored as-is, not CTE-resolved
        dispatched = mock_start.call_args.args[0]
        self.assertEqual(dispatched.node_type, "python")
        self.assertEqual(dispatched.output_name, "result")
        self.assertEqual([i["name"] for i in dispatched.inputs], ["df1"])
        self.assertEqual(dispatched.inputs[0]["query"], "select id from events")

    @parameterized.expand(
        [
            ("query_only_key", ["notebook:write", "query:read"], None, {"tracing"}, 403),
            ("key_with_tracing", ["notebook:write", "query:read", "tracing:read"], None, set(), 200),
            (
                "key_narrowed_after_dispatch",
                ["notebook:write", "query:read", "tracing:read"],
                "narrow",
                {"tracing"},
                403,
            ),
            (
                "key_narrowed_while_kernel_holds_traces",
                ["notebook:write", "query:read", "tracing:read"],
                "narrow_cached",
                None,
                403,
            ),
            # Another execution on the same kernel can cache traces after this run's clean dispatch.
            ("kernel_gained_traces_after_dispatch", ["notebook:write", "query:read"], "gain_cached", None, 403),
            ("key_deleted_after_dispatch", ["notebook:write", "query:read", "tracing:read"], "delete", None, 403),
            (
                "owner_deactivated_after_dispatch",
                ["notebook:write", "query:read", "tracing:read"],
                "deactivate",
                None,
                403,
            ),
            ("key_rolled_after_dispatch", ["notebook:write", "query:read", "tracing:read"], "roll", None, 403),
            ("key_moved_to_other_org", ["notebook:write", "query:read", "tracing:read"], "other_org", None, 403),
            ("key_lost_query_read", ["notebook:write", "query:read", "tracing:read"], "drop_query", None, 403),
            (
                "org_turned_off_member_keys",
                ["notebook:write", "query:read", "tracing:read"],
                "org_bars_keys",
                None,
                403,
            ),
            ("owner_removed_from_org", ["notebook:write", "query:read", "tracing:read"], "remove_member", None, 403),
            ("owner_lost_query_access", ["notebook:write", "query:read", "tracing:read"], "revoke_query", None, 403),
            ("run_deleted", ["notebook:write", "query:read", "tracing:read"], "delete_run", None, 403),
            (
                "owner_lost_notebook_edit",
                ["notebook:write", "query:read", "tracing:read"],
                "notebook_viewer",
                None,
                403,
            ),
            (
                "org_enforced_verified_domains",
                ["notebook:write", "query:read", "tracing:read"],
                "enforce_domains",
                None,
                403,
            ),
            ("org_deactivated", ["notebook:write", "query:read", "tracing:read"], "deactivate_org", None, 403),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_data_plane.get_query_status", return_value=_TRACE_STATUS)
    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_scoped_key_run_reads_trace_tables_only_with_tracing_read(
        self, _name, scopes, key_change, expected_denied, expected_status, _mock_start, _mock_status
    ):
        key = generate_random_token_personal()
        api_key = PersonalAPIKey.objects.create(
            label="notebook run", user=self.user, secure_value=hash_key_value(key), scopes=scopes
        )
        response = self.client.post(
            self.run_url,
            data={"node_id": "py", "node_type": "python", "code": "1", "output_name": "result"},
            format="json",
            headers={"Authorization": f"Bearer {key}"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        run_id = response.json()["run_id"]
        # Dispatch names the kernel before the sandbox fetches; the workflow is mocked here.
        runtime = KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            read_scopes=["tracing"] if key_change in ("narrow_cached", "gain_cached") else [],
        )
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=run_id).update(kernel_runtime_id=runtime.id)
        # The sandbox holds only the data-plane token, and a session would let middleware answer for a deactivated org.
        self.client.logout()
        if key_change in ("narrow", "narrow_cached"):
            api_key.scopes = ["notebook:write", "query:read"]
            api_key.save(update_fields=["scopes"])
        elif key_change == "delete":
            api_key.delete()
        elif key_change == "deactivate":
            self.user.is_active = False
            self.user.save(update_fields=["is_active"])
        elif key_change == "roll":
            api_key.last_rolled_at = timezone.now()
            api_key.save(update_fields=["last_rolled_at"])
        elif key_change == "other_org":
            api_key.scoped_organizations = [str(uuid7())]
            api_key.save(update_fields=["scoped_organizations"])
        elif key_change == "drop_query":
            api_key.scopes = ["notebook:write", "tracing:read"]
            api_key.save(update_fields=["scopes"])
        elif key_change == "remove_member":
            self.organization_membership.delete()
        elif key_change == "revoke_query":
            _restrict_query_access(self)
        elif key_change == "delete_run":
            NotebookNodeRun.objects.for_team(self.team.id).filter(id=response.json()["run_id"]).delete()
        elif key_change == "notebook_viewer":
            set_tracing_access(self, "viewer")
            AccessControl.objects.create(
                team=self.team, resource="notebook", resource_id=str(self.notebook.id), access_level="viewer"
            )
        elif key_change == "deactivate_org":
            self.organization.is_active = False
            self.organization.save(update_fields=["is_active"])
        elif key_change == "enforce_domains":
            self.organization.enforce_verified_domains = True
            self.organization.save(update_fields=["enforce_verified_domains"])
        elif key_change == "org_bars_keys":
            self.organization.available_product_features = [
                {
                    "key": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
                    "name": AvailableFeature.ORGANIZATION_SECURITY_SETTINGS,
                }
            ]
            self.organization.members_can_use_personal_api_keys = False
            self.organization.save(update_fields=["available_product_features", "members_can_use_personal_api_keys"])
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save(update_fields=["level"])
        # The sandbox fetches without the key, so the run carries what the key may not read.
        token = mint_data_plane_token(self.notebook.short_id, self.team.id, self.user.id, run_id)
        denied_at_enqueue: list[frozenset[str]] = []

        def enqueue(**_kwargs):
            denied_at_enqueue.append(current_credential_denied_scopes())
            return SimpleNamespace(id="q1")

        with patch("products.notebooks.backend.sql_v2_data_plane.enqueue_process_query_task", side_effect=enqueue):
            self.client.post(
                "/internal/notebooks/data_plane/query/",
                data=json.dumps({"query": "select name from posthog.trace_spans"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(denied_at_enqueue, [] if expected_denied is None else [frozenset(expected_denied)])
        status = self.client.get("/internal/notebooks/data_plane/query/q1/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(status.status_code, expected_status)
        if key_change in ("narrow", "narrow_cached", "gain_cached"):
            refused = key_change != "narrow"
            with patch("products.notebooks.backend.sql_v2_data_plane.interrupt_sql_v2_run") as interrupt:
                self.client.post("/api/notebooks/sandbox/heartbeat/", HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(interrupt.call_count, 1 if refused else 0)
            with patch(
                "products.notebooks.backend.sql_v2_data_plane.enqueue_process_query_task",
                return_value=SimpleNamespace(id="q2"),
            ) as enqueue_ungated:
                ungated = self.client.post(
                    "/internal/notebooks/data_plane/query/",
                    data=json.dumps({"query": "select 1"}),
                    content_type="application/json",
                    HTTP_AUTHORIZATION=f"Bearer {token}",
                )
            self.assertEqual(ungated.status_code, 403 if refused else 202)
            self.assertEqual(enqueue_ungated.call_count, 0 if refused else 1)
            ungated_status = SimpleNamespace(**{**vars(_TRACE_STATUS), "labels": ["read-scopes-recorded"]})
            with patch("products.notebooks.backend.sql_v2_data_plane.get_query_status", return_value=ungated_status):
                queued_before = self.client.get(
                    "/internal/notebooks/data_plane/query/q0/", HTTP_AUTHORIZATION=f"Bearer {token}"
                )
            self.assertEqual(queued_before.status_code, 403 if refused else 200)

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_python_node_referencing_a_never_run_node_is_rejected(self, mock_start):
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "py",
                "node_type": "python",
                "code": "df1.head()",
                "refs": {"df1": {"node_id": "node-df1"}},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        mock_start.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_sql_node_referencing_a_local_frame_reroutes_to_duckdb(self, mock_start):
        # Journey 5: a local (Python-made) frame can't push to ClickHouse, so the join runs in
        # the sandbox's DuckDB — SQL as written, hogql refs shipped as materialization inputs.
        self._record_done_run("node-df2", "select id from persons")
        code = "select * from df2 join new_events on df2.id = new_events.id limit {limit_rows}"
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "join-node",
                "code": code,
                "variables": [
                    {"name": "limit_rows", "type": "number", "value": 5},
                    {"name": "unrelated", "type": "boolean", "value": True},
                ],
                "refs": {
                    "df2": {"node_id": "node-df2"},
                    "new_events": {"node_id": "node-py", "kind": "local"},
                },
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(run.node_type, NotebookNodeRun.NodeType.DUCKDB)
        self.assertEqual(run.code, code.replace("{limit_rows}", "$limit_rows"))
        dispatched = mock_start.call_args.args[0]
        self.assertEqual(dispatched.node_type, "duckdb")
        self.assertEqual(run.bound_variables, {"limit_rows": 5})
        self.assertEqual(dispatched.variables, run.bound_variables)
        self.assertEqual(
            [(i["name"], i["kind"]) for i in dispatched.inputs], [("df2", "hogql"), ("new_events", "local")]
        )

    @patch(
        "products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run",
        side_effect=RuntimeError("redis unavailable"),
    )
    def test_run_marks_failed_when_direct_enqueue_fails(self, _mock_enqueue):
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(response.status_code, 503)
        run = NotebookNodeRun.objects.for_team(self.team.id).filter(notebook=self.notebook).first()
        assert run is not None
        self.assertEqual(run.status, NotebookNodeRun.Status.FAILED)


class TestSQLV2RunOnAConnection(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbconn1")
        self.run_url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/run/"
        self.source_id = UUIDT()
        # The source is another product's model, which this one may not import (tach). Notebooks
        # only ever reaches it through core's resolver, so stub that seam: what this suite owns is
        # whether notebooks calls it with the right arguments and honors its verdict. The
        # resolver's own RBAC behavior is covered by the direct-connection tests in core.
        # Dispatch resolves the source, and so does the run-result read, from two modules.
        self.mock_resolve_source = MagicMock(return_value=SimpleNamespace(id=self.source_id))
        for target in (
            "products.notebooks.backend.sql_v2_dispatch.get_direct_connection_source",
            "products.notebooks.backend.presentation.views.notebook.get_direct_connection_source",
        ):
            patcher = patch(target, new=self.mock_resolve_source)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, **data: Any):
        return self.client.post(self.run_url, data={"node_id": "n1", **data}, format="json")

    def _record_done_run(self, node_id: str, code: str, connection_id: str | None = None) -> None:
        with team_scope(self.team.id):
            NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id=node_id,
                code=code,
                connection_id=connection_id,
                status=NotebookNodeRun.Status.DONE,
            )

    @patch("products.notebooks.backend.sql_v2_direct.enqueue_process_query_task")
    def test_connection_reaches_the_enqueued_query(self, mock_enqueue):
        # The bug: the cell's connection was dropped at dispatch, so a warehouse query ran
        # against ClickHouse and failed with "Unknown table". The id has to ride the query.
        response = self._post(code="select * from public.users", connection_id=str(self.source_id))
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(str(run.connection_id), str(self.source_id))
        self.assertFalse(run.send_raw_query)
        query_json = mock_enqueue.call_args.kwargs["query_json"]
        self.assertEqual(query_json["connectionId"], str(self.source_id))
        self.assertNotIn("sendRawQuery", query_json)

    @patch("products.notebooks.backend.sql_v2_direct.enqueue_process_query_task")
    def test_raw_mode_ships_engine_sql_untouched(self, mock_enqueue):
        # Raw SQL never reaches the HogQL parser: `::text` and friends would fail to parse, and
        # a query the parser did accept must still arrive verbatim inside the row bound.
        response = self._post(
            code="select id::text from credit.billing_credits",
            connection_id=str(self.source_id),
            send_raw_query=True,
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertTrue(run.send_raw_query)
        self.assertEqual(run.code, "select id::text from credit.billing_credits")
        query_json = mock_enqueue.call_args.kwargs["query_json"]
        self.assertTrue(query_json["sendRawQuery"])
        self.assertIn("select id::text from credit.billing_credits", query_json["query"])
        # Raw mode reads whatever the connection exposes, so it must be gated on a pure-direct
        # source and on this user — a resolver call that dropped either would silently widen access.
        resolve_kwargs = self.mock_resolve_source.call_args.kwargs
        self.assertEqual(resolve_kwargs["user"], self.user)
        self.assertTrue(resolve_kwargs["require_pure_direct"])

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_unknown_connection_fails_the_dispatch(self, mock_enqueue):
        # Fail here rather than stranding a run that can only report an opaque error later.
        self.mock_resolve_source.return_value = None
        response = self._post(code="select 1", connection_id=str(UUIDT()))
        self.assertEqual(response.status_code, 400)
        self.assertIn("connectionId", response.json()["detail"])
        mock_enqueue.assert_not_called()
        self.assertFalse(NotebookNodeRun.objects.for_team(self.team.id).exists())

    @parameterized.expand(
        [
            ("connection_cell_reading_a_posthog_cell", True),
            ("posthog_cell_reading_a_connection_cell", False),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_cross_engine_reference_is_rejected(self, _name, run_on_connection, mock_enqueue):
        # Both directions: a cell's stored SQL only means anything on the engine that ran it, so
        # inlining it as a CTE elsewhere would silently ship the wrong query.
        self._record_done_run(
            "node-df1", "select id from events", connection_id=None if run_on_connection else str(self.source_id)
        )
        response = self._post(
            code="select * from df1",
            refs={"df1": {"node_id": "node-df1"}},
            connection_id=str(self.source_id) if run_on_connection else None,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("last ran on a different connection", response.json()["detail"])
        mock_enqueue.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_python_reading_a_connection_cell_says_what_to_do(self, mock_start):
        # A Python cell materializes upstream results through the data plane, which only reaches
        # PostHog — so it must say that, not tell the user to move a Python cell onto a warehouse.
        self._record_done_run("node-wh", "select * from public.users", connection_id=str(self.source_id))
        response = self._post(
            code="print(wh_df.head())",
            node_type="python",
            refs={"wh_df": {"node_id": "node-wh"}},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Python cells can only read PostHog results", response.json()["detail"])
        mock_start.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_direct.enqueue_process_query_task")
    def test_same_connection_reference_still_inlines(self, mock_enqueue):
        # The rejection above must not swallow the ordinary case: two cells on one connection
        # still compose, so the guard can't just refuse every ref once a connection is set.
        self._record_done_run("node-df1", "select id from events", connection_id=str(self.source_id))
        response = self._post(
            code="select * from df1",
            refs={"df1": {"node_id": "node-df1"}},
            connection_id=str(self.source_id),
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertIn("WITH df1 AS (SELECT id FROM events)", run.code)
        mock_enqueue.assert_called_once()

    def test_reading_a_connection_run_needs_source_access(self):
        # Dispatch gated the source, but the run row outlives that check and this endpoint serves
        # its rows to anyone with notebook + query access. Without a re-check a member denied
        # viewer on the warehouse could poll a colleague's run and read what it pulled.
        with team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                code="select * from public.users",
                connection_id=self.source_id,
                envelope={"status": "ok", "columns": ["id"], "first_page": [[1]]},
                status=NotebookNodeRun.Status.DONE,
            )
        url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run.id}/"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"]["first_page"], [[1]])
        # The read must be resolved for the caller, not for whoever ran the cell.
        self.assertEqual(self.mock_resolve_source.call_args.kwargs["user"], self.user)

        self.mock_resolve_source.return_value = None
        self.assertEqual(self.client.get(url).status_code, 403)

    @parameterized.expand([("browser_session", False, 200), ("project_restricted_api_key", True, 403)])
    def test_reading_raw_rows_from_the_organization_warehouse_grant_needs_a_browser_session(
        self, _name: str, token: bool, expected_status: int
    ) -> None:
        with team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                code="select 1",
                connection_id=self.source_id,
                send_raw_query=True,
                envelope={"status": "ok", "columns": ["id"], "first_page": [[1]]},
                status=NotebookNodeRun.Status.DONE,
            )
        headers = {}
        if token:
            value = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label="project-restricted notebook read",
                user=self.user,
                secure_value=hash_key_value(value),
                scopes=["notebook:read", "query:read"],
                scoped_teams=[self.team.pk],
            )
            headers["Authorization"] = f"Bearer {value}"

        with patch(
            "products.notebooks.backend.presentation.views.notebook.raw_query_uses_organization_grant",
            return_value=True,
        ):
            response = self.client.get(
                f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run.id}/",
                headers=headers,
            )

        self.assertEqual(response.status_code, expected_status, response.content)
        if token:
            self.assertIn("browser session", response.json()["detail"])
        else:
            self.assertEqual(response.json()["result"]["first_page"], [[1]])

    def test_losing_source_access_mid_run_still_lets_the_run_reach_a_terminal_state(self):
        # This poll is the only thing that advances a direct run, and the only place its expiry
        # watchdog fires. Gating before that would strand the run RUNNING forever once access
        # went away — so the row must still finish even though the caller is refused its rows.
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False), team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                code="select * from public.users",
                connection_id=self.source_id,
                status=NotebookNodeRun.Status.RUNNING,
            )
        self.mock_resolve_source.return_value = None

        url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run.id}/"
        self.assertEqual(self.client.get(url).status_code, 403)

        run.refresh_from_db()
        self.assertEqual(run.status, NotebookNodeRun.Status.FAILED)

    @parameterized.expand([("python_frame", False), ("duckdb_node_frame", True)])
    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_local_frame_never_reroutes_a_connection_run_to_the_sandbox(
        self, _name, from_duckdb_run, mock_enqueue, mock_start
    ):
        # Without the guard this takes Journey 5's DuckDB reroute, where the sandbox would run the
        # query against a kernel frame instead of the warehouse the user picked. A SQL node whose
        # last run was duckdb left its result in that same namespace, so it takes the same guard.
        if from_duckdb_run:
            with team_scope(self.team.id):
                NotebookNodeRun.objects.create(
                    team=self.team,
                    notebook=self.notebook,
                    node_id="node-duck",
                    code="select * from new_events",
                    node_type=NotebookNodeRun.NodeType.DUCKDB,
                    status=NotebookNodeRun.Status.DONE,
                )
            refs = {"sql_df": {"node_id": "node-duck"}}
            code = "select * from sql_df"
        else:
            refs = {"new_events": {"node_id": "node-py", "kind": "local"}}
            code = "select * from new_events"
        response = self._post(code=code, refs=refs, connection_id=str(self.source_id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("local dataframe", response.json()["detail"])
        mock_start.assert_not_called()
        mock_enqueue.assert_not_called()


class _RecordingSandbox:
    """Stands in for the docker/Modal sandbox: records control-plane calls.

    `baked_version` stands in for the stamp the image carries. It defaults to None,
    which is an image with no baked package at all, so the probe reports nothing and
    the deploy falls back to the tarball.
    """

    def __init__(self, baked_version: str | None = None):
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.baked_version = baked_version

    def write_file(self, path: str, payload: bytes) -> None:
        self.files[path] = payload

    def execute(self, command: str, timeout_seconds: int | None = None):
        self.commands.append(command)
        launched_baked = self.baked_version is not None and f'= "{self.baked_version}"' in command
        return SimpleNamespace(stdout="nb_kernel_baked_ok\n" if launched_baked else "", exit_code=0)

    def get_connect_credentials(self):
        return SimpleNamespace(url="http://localhost:45678", token="connect-tok")


class TestSQLV2EnsureServer(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbens01")
        self.sandbox = _RecordingSandbox()

    def _create_runtime(self, server_url: str | None = None) -> KernelRuntime:
        return KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url=server_url or "",
        )

    def _ensure(self, reported_version: str | None):
        sandbox_class = SimpleNamespace(get_by_id=lambda _id: self.sandbox)
        with (
            patch("products.notebooks.backend.sql_v2._server_version", return_value=reported_version),
            patch("products.notebooks.backend.sql_v2.get_sandbox_class_for_backend", return_value=sandbox_class),
            patch("products.notebooks.backend.sql_v2._wait_for_server_ready"),
        ):
            return ensure_sql_v2_server(self.notebook, self.user)

    def test_current_server_is_reused_without_control_plane_calls(self):
        # A redeploy on every run would restart the server and wipe the result cache.
        runtime = self._create_runtime(server_url="http://localhost:1")
        result = self._ensure(reported_version=kernel_package_bytes_and_hash()[1])
        self.assertEqual(result.id, runtime.id)
        self.assertEqual(self.sandbox.commands, [])
        self.assertEqual(self.sandbox.files, {})

    def test_stale_server_is_redeployed(self):
        # Missing this redeploy strands sandboxes on old kernel code (e.g. no /page route).
        runtime = self._create_runtime(server_url="http://localhost:1")
        result = self._ensure(reported_version="some-old-version")
        package, _version = kernel_package_bytes_and_hash()
        self.assertEqual(self.sandbox.files["/tmp/nb_kernel.tar.gz"], package)
        self.assertEqual(self.sandbox.files["/tmp/nb_sql_v2_secret"], kernel_server_secret(str(runtime.id)).encode())
        self.assertEqual(result.server_url, "http://localhost:45678")
        self.assertEqual(result.server_connect_token, "connect-tok")

    def test_image_without_the_current_package_still_gets_a_server(self):
        # The baked probe stops the old server before it reads the stamp, so a miss that
        # skipped the tarball would leave the sandbox with no server running at all.
        self._create_runtime(server_url="http://localhost:1")
        self.sandbox.baked_version = "an-older-image"
        self._ensure(reported_version="some-old-version")
        self.assertIn("/tmp/nb_kernel.tar.gz", self.sandbox.files)
        self.assertIn("PYTHONPATH=/tmp/nb_kernel_pkg", self.sandbox.commands[-1])

    def test_matching_image_launches_in_place_without_the_tarball(self):
        # The upload and the tar extract are what baking the package removes. Losing the
        # short-circuit costs a control-plane round trip on every cold start, and nothing
        # at runtime shows it: both paths start an identical server.
        self._create_runtime(server_url="http://localhost:1")
        self.sandbox.baked_version = kernel_package_bytes_and_hash()[1]
        self._ensure(reported_version="some-old-version")
        self.assertNotIn("/tmp/nb_kernel.tar.gz", self.sandbox.files)
        self.assertEqual(len(self.sandbox.commands), 1)
        launch = self.sandbox.commands[0]
        self.assertIn("PYTHONPATH=/opt/nb_kernel_pkg", launch)
        self.assertNotIn("tar -xzf", launch)

    @parameterized.expand([("baked", kernel_package_bytes_and_hash()[1]), ("tarball", None)])
    def test_launch_command_shape_regressions(self, _name: str, baked_version: str | None):
        # Two bugs shipped from this one string: pkill -f of our own module name matches
        # the launch command's shell and kills the deploy; and backgrounding a compound
        # command records a wrapper subshell PID so later redeploys kill nothing.
        self._create_runtime(server_url="http://localhost:1")
        self.sandbox.baked_version = baked_version
        self._ensure(reported_version="some-old-version")
        launch = self.sandbox.commands[-1]
        self.assertNotRegex(launch, r"pkill[^;&]*[^\[]nb_kernel")
        self.assertIn("echo $! > /tmp/nb_kernel_server.pid", launch)
        # The backgrounded segment must be a single simple command (no cd &&-chain).
        nohup_segments = [segment for segment in launch.split(";") if "nohup" in segment]
        self.assertEqual(len(nohup_segments), 1)
        backgrounded = nohup_segments[0].split("&")[0]
        self.assertNotIn("&&", backgrounded)
        self.assertIn("nb_kernel.server", backgrounded)

    def test_no_running_runtime_raises(self):
        with self.assertRaises(SQLV2KernelNotRunning):
            self._ensure(reported_version=None)


class TestSQLV2RunPage(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbpage1")

    def _create_run(
        self,
        status=NotebookNodeRun.Status.DONE,
        node_id="n1",
        code="select 1",
        node_type=NotebookNodeRun.NodeType.HOGQL,
        result_id=None,
    ) -> NotebookNodeRun:
        with team_scope(self.team.id):
            return NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id=node_id,
                status=status,
                code=code,
                node_type=node_type,
                result_id=result_id,
            )

    def _get(self, run_id: str, offset=50, limit=50):
        return self.client.get(
            f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run_id}/page/",
            {"offset": offset, "limit": limit},
        )

    def _create_kernel_run(self, status=NotebookNodeRun.Status.DONE, node_id="n1") -> NotebookNodeRun:
        return self._create_run(
            status=status,
            node_id=node_id,
            code="df1.head()",
            node_type=NotebookNodeRun.NodeType.PYTHON,
            result_id="11111111-1111-1111-1111-111111111111",
        )

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_returns_page_from_kernel(self, mock_fetch):
        mock_fetch.return_value = {"columns": ["a"], "types": [["a", "Int64"]], "rows": [[51]], "has_more": False}
        run = self._create_kernel_run()
        response = self._get(str(run.id))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["rows"], [[51]])
        self.assertEqual(mock_fetch.call_args.kwargs["offset"], 50)
        self.assertEqual(mock_fetch.call_args.kwargs["limit"], 50)

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_stale_run_is_rejected(self, mock_fetch):
        # A newer completed run supersedes this result — paging it would mix two executions.
        old_run = self._create_run()
        self._create_run()  # newer DONE run for the same node
        response = self._get(str(old_run.id))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "stale")
        mock_fetch.assert_not_called()

    def test_kernel_not_running_returns_503(self):
        # No KernelRuntime exists, so the real fetch path raises SQLV2KernelNotRunning.
        run = self._create_kernel_run()
        response = self._get(str(run.id))
        self.assertEqual(response.status_code, 503)

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_hogql_run_paging_is_retired(self, mock_fetch):
        # SQL results page client-side over the rows the result poll serves; the server
        # page endpoint must refuse hogql runs instead of round-tripping to a kernel.
        run = self._create_run()
        response = self._get(str(run.id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("Re-run", response.json()["detail"])
        mock_fetch.assert_not_called()

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_kernel_run_without_result_frame_is_rejected_before_reaching_the_kernel(self, mock_fetch):
        # A python/duckdb run pages by its result frame; no result_id means nothing to slice.
        run = self._create_run(code="df1.head()", node_type=NotebookNodeRun.NodeType.PYTHON, result_id=None)
        response = self._get(str(run.id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("re-run", response.json()["detail"])
        mock_fetch.assert_not_called()

    @parameterized.expand(
        [
            ("running_run", NotebookNodeRun.Status.RUNNING, 400),
            ("failed_run", NotebookNodeRun.Status.FAILED, 400),
        ]
    )
    def test_non_done_run_is_rejected(self, _name, status, expected):
        run = self._create_run(status=status)
        self.assertEqual(self._get(str(run.id)).status_code, expected)

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_query_restricted_member_cannot_page(self, mock_fetch):
        # Paging returns analytics rows, so a query-denied notebook reader must not fetch pages.
        run = self._create_run()
        _restrict_query_access(self)
        self.assertEqual(self._get(str(run.id)).status_code, 403)
        mock_fetch.assert_not_called()

    @patch("products.notebooks.backend.presentation.views.notebook.fetch_sql_v2_page")
    def test_one_in_flight_page_fetch_per_user(self, mock_fetch):
        # Each out-of-cache page fetch holds a web worker for up to the kernel timeout, so a
        # user with a fetch already in flight must be rejected instead of stacking workers.
        mock_fetch.return_value = {"columns": [], "types": [], "rows": [], "has_more": False}
        run = self._create_kernel_run()
        lock_key = sql_v2_page_lock_key(self.team.id, self.user.id)
        cache.add(lock_key, True, timeout=10)
        try:
            response = self._get(str(run.id))
            self.assertEqual(response.status_code, 429)
            mock_fetch.assert_not_called()
        finally:
            cache.delete(lock_key)
        # A finished fetch releases the lock, so back-to-back sequential pages keep working.
        self.assertEqual(self._get(str(run.id)).status_code, 200)
        self.assertEqual(self._get(str(run.id)).status_code, 200)


class TestSQLV2PageDispatch(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbpgd01")
        with team_scope(self.team.id):
            self.node_run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                status=NotebookNodeRun.Status.DONE,
                code="select event from events",
            )

    def _create_runtime(self) -> KernelRuntime:
        return KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:12345",
            server_connect_token="connect-tok",
        )

    def test_raises_without_running_kernel(self):
        with self.assertRaises(SQLV2KernelNotRunning):
            fetch_sql_v2_page(self.notebook, self.user, self.node_run, offset=50, limit=50)

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_posts_run_code_and_paging_to_kernel(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"columns": [], "types": [], "rows": [], "has_more": False}
        runtime = self._create_runtime()
        fetch_sql_v2_page(self.notebook, self.user, self.node_run, offset=100, limit=25)
        self.assertIn("/page", mock_post.call_args.args[0])
        # Credentials ride headers, never the URL — a query-string token lands in access logs.
        self.assertNotIn("?", mock_post.call_args.args[0])
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer connect-tok")
        self.assertTrue(
            kernel_auth.verify_command_token(
                kernel_server_secret(str(runtime.id)), str(self.node_run.id), headers["X-Command-Token"]
            )
        )
        payload = mock_post.call_args.kwargs["json"]
        # The kernel must page the code that produced the result, not whatever the editor holds now.
        self.assertEqual(payload["code"], "select event from events")
        self.assertEqual((payload["offset"], payload["limit"]), (100, 25))

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_kernel_run_pages_by_result_id_not_code(self, mock_post):
        # A python/duckdb result pages by slicing its on-sandbox frame; its code is not a HogQL
        # query, so it must never reach the data plane as one.
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {"columns": [], "types": [], "rows": [], "has_more": False}
        self._create_runtime()
        with team_scope(self.team.id):
            kernel_run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="py1",
                status=NotebookNodeRun.Status.DONE,
                code="df1.head()",
                node_type=NotebookNodeRun.NodeType.PYTHON,
                result_id="6f8ec2f4-3f42-4b0e-9a2e-5f5b1c9d0a11",
            )
        fetch_sql_v2_page(self.notebook, self.user, kernel_run, offset=50, limit=50)
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["result_id"], "6f8ec2f4-3f42-4b0e-9a2e-5f5b1c9d0a11")
        self.assertNotIn("code", payload)
        self.assertNotIn("data_plane_token", payload)

    @parameterized.expand(
        [
            ("outdated_kernel_404", 404, None, SQLV2KernelNotRunning),
            # Token expiry / kernel redeploy — a re-run reissues the token, so it's "re-run" (503), not a query error.
            ("stale_token_401", 401, None, SQLV2KernelNotRunning),
            ("forbidden_403", 403, None, SQLV2KernelNotRunning),
            ("query_error_400", 400, {"error": "no such column"}, SQLV2PageError),
            # Any other non-200 is infrastructure, not a bad query.
            ("kernel_error_500", 500, None, SQLV2KernelNotRunning),
        ]
    )
    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_kernel_error_statuses_map_to_exceptions(self, _name, status_code, body, expected_exception, mock_post):
        mock_post.return_value.status_code = status_code
        mock_post.return_value.json.return_value = body
        self._create_runtime()
        with self.assertRaises(expected_exception):
            fetch_sql_v2_page(self.notebook, self.user, self.node_run, offset=0, limit=50)


@override_settings(DEBUG=False)
class TestSQLV2RunResult(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbres01")

    def _url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run_id}/"

    def _create_run(self, status, envelope=None, error="", node_type=NotebookNodeRun.NodeType.HOGQL) -> NotebookNodeRun:
        with team_scope(self.team.id):
            return NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                status=status,
                envelope=envelope,
                error=error,
                node_type=node_type,
                credential_denied_scopes=[],
            )

    @parameterized.expand(
        [
            (NotebookNodeRun.Status.RUNNING, None, "", None, None),
            (NotebookNodeRun.Status.DONE, {"first_page": [[42]]}, "", {"first_page": [[42]]}, None),
            (NotebookNodeRun.Status.FAILED, None, "boom", None, "boom"),
            # An interrupted run keeps its envelope: the captured stdout/stderr must reach the UI.
            (
                NotebookNodeRun.Status.INTERRUPTED,
                {"stdout": "partial"},
                "Run interrupted.",
                {"stdout": "partial"},
                "Run interrupted.",
            ),
        ]
    )
    def test_result_shape_by_status(self, status, envelope, error, expected_result, expected_error):
        run = self._create_run(status, envelope=envelope, error=error)
        response = self.client.get(self._url(str(run.id)))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], status)
        # result is surfaced when done or interrupted; error when failed or interrupted
        self.assertEqual(body["result"], expected_result)
        self.assertEqual(body["error"], expected_error)

    @parameterized.expand([("00000000-0000-0000-0000-000000000000",), ("not-a-uuid",)])
    def test_missing_or_malformed_run_returns_404(self, run_id):
        self.assertEqual(self.client.get(self._url(run_id)).status_code, 404)

    def test_run_from_another_notebook_is_not_readable(self):
        # IDOR guard: a run belonging to a different notebook in the same team must not be
        # fetchable through this notebook's endpoint, even with a valid run_id.
        other_notebook = Notebook.objects.create(team=self.team, short_id="nbres02")
        with team_scope(self.team.id):
            other_run = NotebookNodeRun.objects.create(
                team=self.team, notebook=other_notebook, node_id="n1", status=NotebookNodeRun.Status.DONE
            )
        self.assertEqual(self.client.get(self._url(str(other_run.id))).status_code, 404)

    def test_result_for_a_specific_cell_requires_a_matching_node_id(self):
        run = self._create_run(NotebookNodeRun.Status.DONE, envelope={"first_page": [[42]]})
        url = self._url(str(run.id))
        self.assertEqual(self.client.get(url, {"node_id": run.node_id}).status_code, 200)
        self.assertEqual(self.client.get(url, {"node_id": "another-cell"}).status_code, 404)

    def test_query_restricted_member_cannot_read_result(self):
        # The result envelope is analytics rows, so a query-denied notebook reader must not read them back.
        run = self._create_run(NotebookNodeRun.Status.DONE, envelope={"first_page": [[42]]})
        _restrict_query_access(self)
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, 403)

    @parameterized.expand(
        [
            # hogql: no query status left, so the run can never complete.
            ("direct", NotebookNodeRun.NodeType.HOGQL, "expired"),
            # python: the sandbox delivers its envelope once with no retry, so a lost
            # delivery leaves nothing able to move the row.
            ("kernel", NotebookNodeRun.NodeType.PYTHON, "never reported"),
        ]
    )
    def test_running_run_expires_to_failed_after_grace(self, _name, node_type, expected_error):
        # This poll is the watchdog for both lanes. Within the grace window it keeps waiting,
        # which for hogql also covers pre-deploy kernel-executed runs whose callback is due.
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False):
            expired = self._create_run(NotebookNodeRun.Status.RUNNING, node_type=node_type)
        body = self.client.get(self._url(str(expired.id))).json()
        self.assertEqual(body["status"], NotebookNodeRun.Status.FAILED)
        self.assertIn(expected_error, body["error"])

        young = self._create_run(NotebookNodeRun.Status.RUNNING, node_type=node_type)
        body = self.client.get(self._url(str(young.id))).json()
        self.assertEqual(body["status"], NotebookNodeRun.Status.RUNNING)

    @patch("products.notebooks.backend.sql_v2_direct.get_query_status")
    def test_query_error_fails_the_direct_run_with_its_message(self, mock_status):
        # An errored query must fail the run with the user-facing message, or the node
        # polls a RUNNING row forever.
        mock_status.return_value = SimpleNamespace(complete=True, error=True, error_message="Query exceeds time budget")
        run = self._create_run(NotebookNodeRun.Status.RUNNING)
        body = self.client.get(self._url(str(run.id))).json()
        self.assertEqual(body["status"], NotebookNodeRun.Status.FAILED)
        self.assertEqual(body["error"], "Query exceeds time budget")

    @parameterized.expand([("none", 403), ("viewer", 200)])
    @patch("products.notebooks.backend.sql_v2_direct.get_query_status")
    def test_trace_bearing_run_follows_the_readers_tracing_access(self, access_level, expected, mock_status):
        set_tracing_access(self, access_level)
        run = self._create_run(NotebookNodeRun.Status.RUNNING)
        mock_status.return_value = _TRACE_STATUS
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)
        # The durable envelope keeps the gate once the query status has expired.
        mock_status.side_effect = QueryNotFoundError()
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)

    @parameterized.expand([("none", 403), ("viewer", 200)])
    @patch("products.notebooks.backend.sql_v2_data_plane.get_query_status", return_value=_TRACE_STATUS)
    def test_kernel_run_output_follows_what_its_kernel_read(self, access_level, expected, _mock_status):
        set_tracing_access(self, access_level)
        producer = User.objects.create_and_join(
            self.organization, "producer@posthog.com", None, level=OrganizationMembership.Level.ADMIN
        )
        runtime = KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=producer,
            read_scopes=[],
        )
        # The second run fetches nothing: it reads a frame the first one left in the kernel.
        fetching, reusing = (
            self._create_run(NotebookNodeRun.Status.RUNNING, node_type=NotebookNodeRun.NodeType.PYTHON)
            for _ in range(2)
        )
        for run in (fetching, reusing):
            with team_scope(self.team.id):
                run.kernel_runtime_id = runtime.id
                run.save(update_fields=["kernel_runtime_id"])
        token = mint_data_plane_token(self.notebook.short_id, self.team.id, producer.id, str(fetching.id))
        response = self.client.get("/internal/notebooks/data_plane/query/q1/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 200)

        for run in (fetching, reusing):
            callback = self.client.post(
                f"/internal/notebooks/runs/{run.id}/result/",
                # A sandbox claiming its output read nothing must not lift the gate.
                data=json.dumps({"envelope": {"status": "ok", "first_page": [["GET /api"]], "read_scopes": []}}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {mint_callback_token(str(run.id), self.team.id)}",
            )
            self.assertEqual(callback.status_code, 200)
            self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)

    @parameterized.expand(
        [
            ("pre_tracking_none", "pre_tracking", "none", 403),
            ("pre_tracking_viewer", "pre_tracking", "viewer", 200),
            ("missing_kernel_none", "missing", "none", 403),
            ("unnamed_kernel_none", "unnamed", "none", 403),
        ]
    )
    def test_kernel_with_unknown_reads_gates_its_output(self, _name, kernel, access_level, expected):
        set_tracing_access(self, access_level)
        # read_scopes is None: the kernel predates read recording, so its cache may hold anything.
        runtime = KernelRuntime.objects.create(
            team=self.team, notebook=self.notebook, notebook_short_id=self.notebook.short_id, user=self.user
        )
        run = self._create_run(NotebookNodeRun.Status.RUNNING, node_type=NotebookNodeRun.NodeType.PYTHON)
        with team_scope(self.team.id):
            run.kernel_runtime_id = None if kernel == "unnamed" else runtime.id
            run.save(update_fields=["kernel_runtime_id"])
        if kernel == "missing":
            runtime.delete()
        callback = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "first_page": [["GET /api"]]}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {mint_callback_token(str(run.id), self.team.id)}",
        )
        self.assertEqual(callback.status_code, 200)
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)

    @patch("products.notebooks.backend.sql_v2_data_plane.get_query_status", return_value=_TRACE_STATUS)
    def test_retried_run_is_gated_on_the_kernel_that_produced_it(self, _mock_status):
        set_tracing_access(self, "viewer")
        producing, replacement = (
            KernelRuntime.objects.create(
                team=self.team,
                notebook=self.notebook,
                notebook_short_id=self.notebook.short_id,
                user=self.user,
                read_scopes=[],
            )
            for _ in range(2)
        )
        run = self._create_run(NotebookNodeRun.Status.RUNNING, node_type=NotebookNodeRun.NodeType.PYTHON)
        # A retried dispatch moved the run to a fresh kernel while the first one was still running it.
        with team_scope(self.team.id):
            run.kernel_runtime_id = replacement.id
            run.save(update_fields=["kernel_runtime_id"])
        # The first kernel fetches trace rows and reports, with the tokens it was dispatched with.
        token = mint_data_plane_token(
            self.notebook.short_id, self.team.id, self.user.id, str(run.id), str(producing.id)
        )
        fetch = self.client.get("/internal/notebooks/data_plane/query/q1/", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(fetch.status_code, 200)
        callback = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "first_page": [["GET /api"]]}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {mint_callback_token(str(run.id), self.team.id, str(producing.id))}",
        )
        self.assertEqual(callback.status_code, 200)
        # The replacement then reports a clean result for the same run. Rows copied from the first
        # result, such as widget snapshots, are still checked against this run's scopes.
        replacement_callback = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "first_page": [[1]]}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {mint_callback_token(str(run.id), self.team.id, str(replacement.id))}",
        )
        self.assertEqual(replacement_callback.status_code, 200)

        AccessControl.objects.filter(team=self.team, resource="tracing").update(access_level="none")
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, 403)

    @parameterized.expand([("kernel_none", "none", 403), ("kernel_viewer", "viewer", 200)])
    def test_result_stored_before_reads_were_recorded(self, _name, access_level, expected):
        set_tracing_access(self, access_level)
        run = self._create_run(
            NotebookNodeRun.Status.DONE,
            envelope={"first_page": [["GET /api"]]},
            node_type=NotebookNodeRun.NodeType.PYTHON,
        )
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)

    @parameterized.expand([("none", None), ("viewer", "KeyError: 'GET /api'")])
    def test_state_hides_a_kernel_error_from_readers_denied_what_it_read(self, access_level, expected_error):
        set_tracing_access(self, access_level)
        self.notebook.content = {
            "type": "doc",
            "content": [
                {
                    "type": "ph-markdown-notebook",
                    "attrs": {
                        "nodeId": "markdown-notebook-v2",
                        "markdown": '<PythonV2 nodeId="n1" code="x = 1" returnVariable="x" />',
                    },
                }
            ],
        }
        self.notebook.save()
        self._create_run(
            NotebookNodeRun.Status.FAILED,
            envelope={"status": "error", "read_scopes": ["tracing"], "columns": ["name"], "row_count": 1},
            error="KeyError: 'GET /api'",
            node_type=NotebookNodeRun.NodeType.PYTHON,
        )
        response = self.client.get(f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/state/")
        self.assertEqual(response.status_code, 200)
        (cell,) = [cell for cell in response.json()["cells"] if cell["node_id"] == "n1"]
        self.assertEqual(cell["last_run"]["error"], expected_error)

    @parameterized.expand(
        [
            ("stored_run_none", False, "none", 403),
            ("stored_run_viewer", False, "viewer", 200),
            # A status a pre-deploy worker completed carries no labels, which must not read as "no gated reads".
            ("old_status_none", True, "none", 403),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_direct.get_query_status")
    def test_a_run_stored_before_read_scopes_is_gated_on_its_query(
        self, _name, from_old_status, access_level, expected, mock_status
    ):
        set_tracing_access(self, access_level)
        if from_old_status:
            mock_status.return_value = SimpleNamespace(**{**vars(_TRACE_STATUS), "labels": None})
            run = self._create_run(NotebookNodeRun.Status.RUNNING)
        else:
            mock_status.side_effect = QueryNotFoundError()
            run = self._create_run(NotebookNodeRun.Status.DONE, envelope={"first_page": [["GET /api"]]})
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=run.id).update(
            code="select name from posthog.trace_spans"
        )
        self.assertEqual(self.client.get(self._url(str(run.id))).status_code, expected)

    @parameterized.expand([("none", 403), ("viewer", 200)])
    @patch(
        "products.notebooks.backend.presentation.views.notebook.introspect_in_kernel",
        return_value={"found": True, "text": "GET /api"},
    )
    def test_kernel_inspection_follows_what_the_kernel_read(self, access_level, expected, _introspect):
        set_tracing_access(self, access_level)
        KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            sandbox_id="sandbox-1",
            read_scopes=["tracing"],
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/kernel/inspect/",
            data={"code": "spans", "cursor_pos": 5, "detail_level": 1},
            format="json",
        )
        self.assertEqual(response.status_code, expected)

    @patch("products.notebooks.backend.sql_v2_direct.get_query_status")
    def test_completed_query_never_overwrites_an_interrupt(self, mock_status):
        # The race: the user interrupts while a poller holds a stale RUNNING row and the
        # query then completes. The guarded transition must let the interrupt stand.
        run = self._create_run(NotebookNodeRun.Status.RUNNING)
        stale = NotebookNodeRun.objects.for_team(self.team.id).get(id=run.id)
        NotebookNodeRun.objects.for_team(self.team.id).filter(id=run.id).update(
            status=NotebookNodeRun.Status.INTERRUPTED
        )
        mock_status.return_value = SimpleNamespace(
            complete=True,
            error=False,
            error_message=None,
            results={"columns": ["a"], "types": [["a", "Int64"]], "results": [[1]]},
        )
        self.assertIsNone(sync_direct_run(stale))
        reloaded = NotebookNodeRun.objects.for_team(self.team.id).get(id=run.id)
        self.assertEqual(reloaded.status, NotebookNodeRun.Status.INTERRUPTED)
        self.assertIsNone(reloaded.envelope)


class TestSQLV2RunInterrupt(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbint01")
        with team_scope(self.team.id):
            # A kernel-lane run: interrupt round-trips to the kernel only for these.
            self.node_run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                status=NotebookNodeRun.Status.RUNNING,
                code="df1.head()",
                node_type=NotebookNodeRun.NodeType.PYTHON,
            )

    def _url(self, run_id: str) -> str:
        return f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run_id}/interrupt/"

    def _create_runtime(self, user=None) -> KernelRuntime:
        return KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=user or self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:12345",
            server_connect_token="connect-tok",
        )

    def _reload_run(self) -> NotebookNodeRun:
        return NotebookNodeRun.objects.for_team(self.team.id).get(id=self.node_run.id)

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_interrupt_posts_run_scoped_command_to_kernel(self, mock_post):
        mock_post.return_value.status_code = 200
        mock_post.return_value.raw.read.return_value = b'{"interrupted": true, "known": true}'
        runtime = self._create_runtime()

        response = self.client.post(self._url(str(self.node_run.id)))

        self.assertEqual(response.status_code, 202)
        self.assertIn("/interrupt", mock_post.call_args.args[0])
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer connect-tok")
        self.assertTrue(
            kernel_auth.verify_command_token(
                kernel_server_secret(str(runtime.id)), str(self.node_run.id), headers["X-Command-Token"]
            )
        )
        # The terminal state must come from the sandbox's callback, not from this endpoint.
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    @parameterized.expand(
        [
            (NotebookNodeRun.Status.DONE,),
            (NotebookNodeRun.Status.FAILED,),
            (NotebookNodeRun.Status.INTERRUPTED,),
        ]
    )
    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_interrupt_of_terminal_run_never_reaches_the_kernel(self, status, mock_post):
        self._create_runtime()
        self.node_run.status = status
        self.node_run.save(update_fields=["status"])

        response = self.client.post(self._url(str(self.node_run.id)))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], status)
        mock_post.assert_not_called()
        self.assertEqual(self._reload_run().status, status)

    def test_unreachable_kernel_marks_run_interrupted(self):
        # No kernel means the callback can never arrive; interrupt is the user's escape
        # hatch out of a RUNNING-forever row.
        response = self.client.post(self._url(str(self.node_run.id)))

        self.assertEqual(response.status_code, 200)
        run = self._reload_run()
        self.assertEqual(run.status, NotebookNodeRun.Status.INTERRUPTED)
        self.assertTrue(run.error)

    def test_run_on_a_collaborators_kernel_is_not_marked_terminal(self):
        # Kernels are per user: another editor's kernel may still be executing this run, so
        # the requester's unreachable-kernel path must not falsely terminate a live run.
        other_user = self._create_user("collaborator@posthog.com")
        self._create_runtime(user=other_user)

        response = self.client.post(self._url(str(self.node_run.id)))

        self.assertEqual(response.status_code, 409)
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_run_unknown_to_the_kernel_stays_running(self, mock_post):
        # Dispatch may still be in flight (Temporal): nothing was stopped, so the run must
        # not be marked terminal and the client is told to retry.
        mock_post.return_value.status_code = 200
        mock_post.return_value.raw.read.return_value = b'{"interrupted": false, "known": false}'
        self._create_runtime()

        response = self.client.post(self._url(str(self.node_run.id)))

        self.assertEqual(response.status_code, 202)
        self.assertIn("detail", response.json())
        self.assertEqual(self._reload_run().status, NotebookNodeRun.Status.RUNNING)

    @parameterized.expand([("query_cancelled", None), ("cancellation_failed", Exception("cluster unreachable"))])
    @patch("products.notebooks.backend.sql_v2.requests.post")
    @patch("products.notebooks.backend.sql_v2_direct.cancel_query")
    def test_direct_sql_run_interrupt_stops_the_query_without_a_kernel(
        self, _name, cancel_error, mock_cancel_query, mock_post
    ):
        # A direct (hogql) run has no kernel to signal: interrupt marks the row abandoned and
        # stops the query at the manager, even when a live kernel exists for this user. A failed
        # cancellation must not turn the user's Stop into an error.
        mock_cancel_query.side_effect = cancel_error
        self._create_runtime()
        with team_scope(self.team.id):
            sql_run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n2",
                status=NotebookNodeRun.Status.RUNNING,
                code="select 1",
            )

        response = self.client.post(self._url(str(sql_run.id)))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], NotebookNodeRun.Status.INTERRUPTED)
        mock_post.assert_not_called()
        # The private derived id, not the run id: that is what the query was enqueued under.
        mock_cancel_query.assert_called_once_with(self.team.id, notebook_direct_query_id(str(sql_run.id)))
        reloaded = NotebookNodeRun.objects.for_team(self.team.id).get(id=sql_run.id)
        self.assertEqual(reloaded.status, NotebookNodeRun.Status.INTERRUPTED)
        self.assertTrue(reloaded.error)

    def test_run_from_another_notebook_is_404(self):
        # IDOR guard: a run id from a different notebook must not be interruptible (or even
        # discoverable) through this notebook's endpoint.
        other_notebook = Notebook.objects.create(team=self.team, short_id="nbint02")
        with team_scope(self.team.id):
            other_run = NotebookNodeRun.objects.create(
                team=self.team, notebook=other_notebook, node_id="n1", status=NotebookNodeRun.Status.RUNNING
            )
        response = self.client.post(self._url(str(other_run.id)))
        self.assertEqual(response.status_code, 404)
        reloaded = NotebookNodeRun.objects.for_team(self.team.id).get(id=other_run.id)
        self.assertEqual(reloaded.status, NotebookNodeRun.Status.RUNNING)


class TestSQLV2Activities(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbact01")

    def _create_run(self) -> NotebookNodeRun:
        with team_scope(self.team.id):
            return NotebookNodeRun.objects.create(
                team=self.team, notebook=self.notebook, node_id="n1", status=NotebookNodeRun.Status.RUNNING
            )

    def _run_input(self, run: NotebookNodeRun) -> SQLV2RunInput:
        return SQLV2RunInput(
            run_id=str(run.id),
            notebook_short_id=self.notebook.short_id,
            team_id=self.team.id,
            user_id=self.user.id,
            code="select 1",
        )

    def _reload(self, run: NotebookNodeRun) -> NotebookNodeRun:
        return NotebookNodeRun.objects.for_team(self.team.id).get(id=run.id)

    @parameterized.expand(
        [
            ("cell_restricted_key", False, ["tracing"], "viewer", False, None, False),
            ("notebook_restricted_key", True, ["tracing"], "viewer", False, None, False),
            ("unknown_history", False, None, "viewer", False, None, False),
            ("cell_access_revoked", False, ["tracing"], "none", True, None, False),
            ("notebook_access_revoked", True, ["tracing"], "none", True, None, False),
            ("cell_allowed", False, ["tracing"], "viewer", True, None, True),
            ("notebook_allowed", True, ["tracing"], "viewer", True, None, True),
            ("clean_kernel", False, [], "viewer", False, None, True),
            ("cell_key_narrowed_after_dispatch", False, ["tracing"], "viewer", True, "narrow", False),
            ("notebook_key_narrowed_after_dispatch", True, ["tracing"], "viewer", True, "narrow", False),
            ("cell_key_deleted_after_dispatch", False, ["tracing"], "viewer", True, "delete", False),
        ]
    )
    def test_async_dispatch_authorizes_the_cached_kernel(
        self,
        _name: str,
        whole_notebook: bool,
        read_scopes: list[str] | None,
        access_level: str,
        tracing_scope: bool,
        key_change: str | None,
        allowed: bool,
    ) -> None:
        self.notebook.content = {
            "type": "doc",
            "content": [
                {"type": "ph-markdown-notebook", "attrs": {"markdown": '<PythonV2 nodeId="py" code="result = 1" />'}}
            ],
        }
        self.notebook.save(update_fields=["content"])
        KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sandbox-1",
            server_url="http://kernel.example.com",
            read_scopes=read_scopes,
        )
        key = generate_random_token_personal()
        scopes = ["notebook:write", "query:read"] + (["tracing:read"] if tracing_scope else [])
        api_key = PersonalAPIKey.objects.create(
            label="notebook run", user=self.user, secure_value=hash_key_value(key), scopes=scopes
        )
        queued: list[SQLV2RunInput] = []
        with (
            patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow", side_effect=queued.append),
            patch("products.notebooks.backend.presentation.views.notebook.start_notebook_run_workflow"),
        ):
            endpoint = "runs" if whole_notebook else "sql_v2/run"
            response = self.client.post(
                f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/{endpoint}/",
                data={} if whole_notebook else {"node_id": "py", "node_type": "python", "code": "result = 1"},
                format="json",
                headers={"Authorization": f"Bearer {key}"},
            )
            assert response.status_code == 200, response.content
            if whole_notebook:
                dispatch_notebook_cell_activity(
                    NotebookRunCellInput(notebook_run_id=response.json()["run_id"], team_id=self.team.id, index=0)
                )

        if key_change == "narrow":
            api_key.scopes = ["notebook:write", "query:read"]
            api_key.save(update_fields=["scopes"])
        elif key_change == "delete":
            api_key.delete()
        set_tracing_access(self, access_level)
        with (
            patch(
                "products.notebooks.backend.sql_v2.requests.get",
                return_value=Mock(status_code=200, json=lambda: {"version": kernel_package_bytes_and_hash()[1]}),
            ),
            patch("products.notebooks.backend.sql_v2.requests.post") as post,
        ):
            dispatch_sql_v2_run_activity(queued[0])
            if allowed:
                assert post.call_args.args[0] == "http://kernel.example.com/run"
                assert post.call_args.kwargs["json"]["node"]["code"] == "result = 1"
            else:
                assert post.call_args_list == []
                run = NotebookNodeRun.objects.for_team(self.team.id).get(id=queued[0].run_id)
                assert run.status == NotebookNodeRun.Status.FAILED

    @parameterized.expand(
        [
            # A kernel-lane run with no kernel must provision one and dispatch, not dead-end on "start the instance first".
            ("provisions_and_dispatches", False, 1, 2, NotebookNodeRun.Status.RUNNING),
            # A key revoked while the run was queued must not start a sandbox for it.
            ("key_revoked_while_queued", True, 0, 0, NotebookNodeRun.Status.FAILED),
        ]
    )
    @patch("products.notebooks.backend.temporal.sql_v2.dispatch_sql_v2_run")
    @patch("products.notebooks.backend.temporal.sql_v2.get_kernel_runtime")
    def test_dispatch_activity_provisions_kernel_when_missing(
        self,
        _name,
        key_revoked,
        expected_ensures,
        expected_dispatches,
        expected_status,
        mock_get_runtime,
        mock_dispatch,
    ):
        mock_dispatch.side_effect = [SQLV2KernelNotRunning(), None]
        run = self._create_run()
        if key_revoked:
            api_key = PersonalAPIKey.objects.create(
                label="notebook run",
                user=self.user,
                secure_value=hash_key_value(generate_random_token_personal()),
                scopes=["notebook:write", "query:read"],
            )
            NotebookNodeRun.objects.for_team(self.team.id).filter(id=run.id).update(
                user=self.user, credential_personal_api_key_id=api_key.id, credential_denied_scopes=[]
            )
            api_key.delete()
        dispatch_sql_v2_run_activity(self._run_input(run))
        self.assertEqual(mock_get_runtime.return_value.ensure.call_count, expected_ensures)
        self.assertEqual(mock_dispatch.call_count, expected_dispatches)
        self.assertEqual(self._reload(run).status, expected_status)

    @patch("products.notebooks.backend.temporal.sql_v2.dispatch_sql_v2_run", side_effect=SQLV2KernelNotRunning())
    @patch("products.notebooks.backend.temporal.sql_v2.get_kernel_runtime")
    def test_dispatch_activity_raises_when_provisioning_fails(self, mock_get_runtime, _mock_dispatch):
        # A provisioning failure must raise out of the activity so Temporal retries and,
        # on exhaustion, the workflow marks the run failed — never a silent RUNNING row.
        mock_get_runtime.return_value.ensure.side_effect = RuntimeError("no sandbox capacity")
        run = self._create_run()
        with self.assertRaises(RuntimeError):
            dispatch_sql_v2_run_activity(self._run_input(run))
        self.assertEqual(self._reload(run).status, NotebookNodeRun.Status.RUNNING)

    @patch("products.notebooks.backend.sql_v2._server_version")
    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_dispatch_activity_posts_to_ready_server(self, mock_post, mock_version):
        mock_version.return_value = kernel_package_bytes_and_hash()[1]  # server already at the deployed version
        run = self._create_run()
        runtime = KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:12345",
            server_connect_token="connect-tok",
        )
        dispatch_sql_v2_run_activity(self._run_input(run))
        mock_post.assert_called_once()
        self.assertIn("/run", mock_post.call_args.args[0])
        # Credentials ride headers, never the URL — a query-string token lands in access logs.
        self.assertNotIn("?", mock_post.call_args.args[0])
        headers = mock_post.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer connect-tok")
        self.assertTrue(
            kernel_auth.verify_command_token(
                kernel_server_secret(str(runtime.id)), str(run.id), headers["X-Command-Token"]
            )
        )
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["code"], "select 1")
        # Dropping cache_limit silently degrades every page fetch into a ClickHouse re-query.
        self.assertGreater(payload["cache_limit"], payload["page_limit"])
        # The kernel needs both legs to complete a run: the data plane to fetch, the callback to report.
        claims = verify_data_plane_token(payload["data_plane_token"])
        self.assertEqual((claims.notebook_short_id, claims.team_id), (self.notebook.short_id, self.team.id))
        self.assertIn("/internal/notebooks/data_plane/query/", payload["data_plane_url"])
        # Without it the kernel sends no heartbeat, and the watchdog fails any cell that runs past its budget.
        self.assertIn("/api/notebooks/sandbox/heartbeat/", payload["heartbeat_url"])
        self.assertEqual(self._reload(run).status, NotebookNodeRun.Status.RUNNING)

    @parameterized.expand([("user_denied", "none", []), ("credential_denied", None, ["tracing"])])
    @patch("products.notebooks.backend.sql_v2._server_version")
    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_dispatch_activity_withholds_code_from_a_kernel_holding_unreadable_data(
        self,
        _name: str,
        access_level: str | None,
        credential_denied: list[str],
        mock_post: Mock,
        mock_version: Mock,
    ) -> None:
        mock_version.return_value = kernel_package_bytes_and_hash()[1]
        if access_level:
            set_tracing_access(self, access_level)
        run = self._create_run()
        run.credential_denied_scopes = credential_denied
        run.save(update_fields=["credential_denied_scopes"])
        KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:12345",
            server_connect_token="connect-tok",
            read_scopes=["tracing"],
        )
        dispatch_sql_v2_run_activity(replace(self._run_input(run), node_type="python"))
        mock_post.assert_not_called()
        self.assertEqual(self._reload(run).status, NotebookNodeRun.Status.FAILED)

    def test_mark_failed_activity(self):
        run = self._create_run()
        mark_sql_v2_run_failed_activity(self._run_input(run))
        self.assertEqual(self._reload(run).status, NotebookNodeRun.Status.FAILED)


class TestSQLV2CommandToken(SimpleTestCase):
    # Backend mints (sql_v2), the in-sandbox kernel verifies (kernel.auth) — this
    # round-trip is the contract that keeps the two HMAC implementations in sync.
    def test_valid_token_verifies(self):
        secret = kernel_server_secret("rt-1")
        self.assertTrue(kernel_auth.verify_command_token(secret, "run-1", mint_command_token(secret, "run-1")))

    @parameterized.expand(
        [
            ("wrong_run_id", lambda s: (s, "run-2", mint_command_token(s, "run-1"))),
            ("wrong_secret", lambda s: (kernel_server_secret("rt-2"), "run-1", mint_command_token(s, "run-1"))),
            ("tampered_signature", lambda s: (s, "run-1", mint_command_token(s, "run-1")[:-1] + "x")),
            ("expired", lambda s: (s, "run-1", mint_command_token(s, "run-1", ttl_seconds=-1))),
            ("garbage", lambda s: (s, "run-1", "not-a-token")),
        ]
    )
    def test_invalid_tokens_rejected(self, _name, make_case):
        verify_secret, run_id, token = make_case(kernel_server_secret("rt-1"))
        self.assertFalse(kernel_auth.verify_command_token(verify_secret, run_id, token))


class TestSQLV2DataPlaneToken(SimpleTestCase):
    def test_round_trip(self):
        token = mint_data_plane_token("nb123", 7, 42)
        self.assertEqual(
            verify_data_plane_token(token), DataPlaneClaims(notebook_short_id="nb123", team_id=7, user_id=42)
        )

    @parameterized.expand(
        [
            ("tampered", lambda: mint_data_plane_token("nb123", 7, 42)[:-2] + "xx"),
            ("wrong_salt", lambda: mint_callback_token("run-1", 7)),
            ("garbage", lambda: "not-a-token"),
        ]
    )
    def test_invalid_tokens_rejected(self, _name, make_token):
        with self.assertRaises(signing.BadSignature):
            verify_data_plane_token(make_token())


class TestNotebookFlagResolution(SimpleTestCase):
    @parameterized.expand([("enabled", True), ("disabled", False)])
    def test_frame_store_flag_is_its_own_flag(self, _name, flag_value):
        # Every other frame-store test patches is_frame_store_enabled, so this is the only
        # place the flag key is checked. Object storage must remain independently gated.
        from products.notebooks.backend.sql_v2 import NOTEBOOKS_FRAME_STORE_FLAG, is_frame_store_enabled

        # A structural stub, not a User row: the helper only reads distinct_id and
        # organization, so this keeps the case off the database.
        user: Any = SimpleNamespace(distinct_id="user-distinct-id", organization=None)
        with patch("products.notebooks.backend.sql_v2.posthoganalytics.feature_enabled") as feature_enabled:
            feature_enabled.return_value = flag_value
            self.assertEqual(is_frame_store_enabled(user), flag_value)
        self.assertEqual(feature_enabled.call_args.args[0], NOTEBOOKS_FRAME_STORE_FLAG)
        self.assertEqual(NOTEBOOKS_FRAME_STORE_FLAG, "notebooks-frame-store")


class TestSQLV2DataPlaneEndpoint(APIBaseTest):
    URL = "/internal/notebooks/data_plane/query/"

    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbdp001")
        # Object delivery needs the deployment setting and a per-user rollout flag. These
        # cases exercise the transport, so put the user in the rollout; the fallback case
        # below overrides this to cover the other side.
        rollout = patch("products.notebooks.backend.sql_v2_data_plane.is_frame_store_enabled", return_value=True)
        rollout.start()
        self.addCleanup(rollout.stop)

    def _post(self, body: dict, token: str | None = None):
        kwargs: dict[str, Any] = {"data": json.dumps(body), "content_type": "application/json"}
        if token is not None:
            kwargs["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        return self.client.post(self.URL, **kwargs)

    def _token(self, short_id: str | None = None) -> str:
        return mint_data_plane_token(short_id or self.notebook.short_id, self.team.id, self.user.id)

    def _get_status(self, query_id: str, token: str | None = None):
        return self.client.get(
            f"{self.URL}{query_id}/",
            HTTP_AUTHORIZATION=f"Bearer {token or self._token()}",
        )

    def _run_to_completion(self, body: dict):
        # Celery is eager in tests, so the enqueue executes inline and the first
        # status poll is already terminal — the same protocol the kernel follows.
        response = self._post(body, token=self._token())
        self.assertEqual(response.status_code, 202, response.content)
        query_id = response.json()["query_id"]
        return self._get_status(query_id)

    def test_runs_query_and_returns_arrow(self):
        response = self._run_to_completion({"query": "select 1 as answer"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Content-Type"], "application/vnd.apache.arrow.stream")
        columns, rows, types = decode_arrow_stream(response.content)
        self.assertEqual(columns, ["answer"])
        self.assertEqual(rows, [(1,)])
        # The real ClickHouse type must survive the Arrow round-trip (schema metadata).
        self.assertEqual(types[0][0], "answer")
        self.assertIn("Int", types[0][1])

    @parameterized.expand(
        [
            # The reviewer's case on #88304: a python cell materializes one input per upstream
            # node, in sequence, each with its own 11 minute data-plane deadline. Measured from
            # dispatch, a two-input cell outruns the 20 minute budget while working correctly,
            # and the watchdog fails it. A fetch is the kernel's only sign of life mid-run, so
            # it has to move the clock.
            ("running_run_stays_alive", "query", NotebookNodeRun.Status.RUNNING, False, NotebookNodeRun.Status.RUNNING),
            # And the guard on the other side: a fetch arriving after the run already finished
            # must not revive its clock, or a late straggler would resurrect a settled row.
            ("finished_run_is_not_revived", "query", NotebookNodeRun.Status.DONE, False, NotebookNodeRun.Status.DONE),
            # A cell that trains a model for hours fetches nothing; its heartbeat is the only sign of life.
            (
                "heartbeat_keeps_running_run_alive",
                "heartbeat",
                NotebookNodeRun.Status.RUNNING,
                False,
                NotebookNodeRun.Status.RUNNING,
            ),
            ("heartbeat_does_not_revive", "heartbeat", NotebookNodeRun.Status.DONE, False, NotebookNodeRun.Status.DONE),
            # A refused run's heartbeat asks the kernel to stop it and never renews it, so the watchdog frees its slots.
            (
                "heartbeat_of_a_refused_run_interrupts_it",
                "heartbeat",
                NotebookNodeRun.Status.RUNNING,
                True,
                NotebookNodeRun.Status.FAILED,
                True,
            ),
            # A retry repoints the run at a clean kernel, but the token's kernel still caches traces the owner lost.
            (
                "heartbeat_of_a_kernel_holding_data_its_owner_lost",
                "heartbeat",
                NotebookNodeRun.Status.RUNNING,
                True,
                NotebookNodeRun.Status.FAILED,
                False,
                True,
            ),
            # A lost dispatch acknowledgement can fail the row while the kernel still runs the cell.
            (
                "heartbeat_of_a_failed_row_still_interrupts_its_kernel",
                "heartbeat",
                NotebookNodeRun.Status.FAILED,
                False,
                NotebookNodeRun.Status.FAILED,
                False,
                True,
            ),
        ]
    )
    def test_a_data_plane_request_resets_the_run_watchdog_clock(
        self, _name, endpoint, initial_status, expect_expired, expected_status, user_removed=False, lost_tracing=False
    ):
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False), team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                node_type=NotebookNodeRun.NodeType.PYTHON,
                status=initial_status,
                user=self.user if user_removed or lost_tracing else None,
                credential_denied_scopes=[],
            )
        if user_removed:
            self.organization_membership.delete()
            self.client.logout()
        runtime_id = None
        if lost_tracing:
            kernels = [
                KernelRuntime.objects.create(
                    team=self.team,
                    notebook=self.notebook,
                    notebook_short_id=self.notebook.short_id,
                    user=self.user,
                    status=KernelRuntime.Status.RUNNING,
                    backend=KernelRuntime.Backend.DOCKER,
                    read_scopes=read_scopes,
                )
                for read_scopes in (["tracing"], [])
            ]
            runtime_id = str(kernels[0].id)
            NotebookNodeRun.objects.for_team(self.team.id).filter(id=run.id).update(kernel_runtime_id=kernels[1].id)
            set_tracing_access(self, "none")
        token = mint_data_plane_token(self.notebook.short_id, self.team.id, self.user.id, str(run.id), runtime_id)
        if endpoint == "query":
            self.assertEqual(self._post({"query": "select 1"}, token=token).status_code, 202)
        else:
            with patch("products.notebooks.backend.sql_v2_data_plane.interrupt_sql_v2_run") as interrupt:
                response = self.client.post("/api/notebooks/sandbox/heartbeat/", HTTP_AUTHORIZATION=f"Bearer {token}")
            self.assertEqual(response.status_code, 204)
            refused = user_removed or lost_tracing
            self.assertEqual([c.args[2].id for c in interrupt.call_args_list], [run.id] if refused else [])
            if lost_tracing:
                self.assertEqual(str(interrupt.call_args.args[3].id), runtime_id)

        from products.notebooks.backend.sql_v2_runs import expire_stale_kernel_run

        run.refresh_from_db()
        self.assertEqual(expire_stale_kernel_run(run), expect_expired)
        self.assertEqual(run.status, expected_status)

    @parameterized.expand(
        [
            (
                "running_run_is_checked_again",
                NotebookNodeRun.Status.RUNNING,
                5 * 60,
                15 * 60,
                NotebookNodeRun.Status.RUNNING,
            ),
            (
                "quiet_run_fails_and_ends_the_watch",
                NotebookNodeRun.Status.RUNNING,
                21 * 60,
                None,
                NotebookNodeRun.Status.FAILED,
            ),
            ("finished_run_ends_the_watch", NotebookNodeRun.Status.DONE, 5 * 60, None, NotebookNodeRun.Status.DONE),
        ]
    )
    def test_watchdog_activity_schedules_the_next_check(
        self, _name, initial_status, quiet_seconds, expected_wait, expected_status
    ):
        from products.notebooks.backend.temporal.sql_v2 import SQLV2RunInput, expire_sql_v2_run_activity

        with time_machine.travel("2026-07-01T00:00:00Z", tick=False), team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                node_type=NotebookNodeRun.NodeType.PYTHON,
                status=initial_status,
            )
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False) as traveller:
            traveller.shift(quiet_seconds)
            wait = expire_sql_v2_run_activity(
                SQLV2RunInput(team_id=self.team.id, run_id=str(run.id), notebook_short_id=self.notebook.short_id)
            )

        self.assertEqual(wait, expected_wait)
        run.refresh_from_db()
        self.assertEqual(run.status, expected_status)

    def test_heartbeat_rejects_a_bad_token(self):
        response = self.client.post("/api/notebooks/sandbox/heartbeat/", HTTP_AUTHORIZATION="Bearer nope")
        self.assertEqual(response.status_code, 401)

    def test_a_fetch_without_a_run_claim_touches_no_run(self):
        # Tokens minted before the run claim existed stay valid across the deploy that adds
        # it. They fetch data as before; they just cannot advance any run's clock.
        with time_machine.travel("2026-07-01T00:00:00Z", tick=False), team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="n1",
                node_type=NotebookNodeRun.NodeType.PYTHON,
                status=NotebookNodeRun.Status.RUNNING,
            )
        self.assertEqual(self._post({"query": "select 1"}, token=self._token()).status_code, 202)

        from products.notebooks.backend.sql_v2_runs import expire_stale_kernel_run

        run.refresh_from_db()
        self.assertTrue(expire_stale_kernel_run(run))

    def test_outer_limit_and_offset_cap_the_page(self):
        response = self._run_to_completion({"query": "select number from numbers(10)", "limit": 3, "offset": 2})
        self.assertEqual(response.status_code, 200, response.content)
        _columns, rows, _types = decode_arrow_stream(response.content)
        self.assertEqual(rows, [(2,), (3,), (4,)])

    def test_inline_materialization_stays_clipped_at_the_row_ceiling(self):
        # The kernel executor fetches whole frames with limit=_MATERIALIZE_ROW_CAP (2M, not
        # importable here: the executor module needs jupyter_client). The serializer must
        # accept that limit (it once capped at 1000, 400-ing every materialization). The
        # inline path is the frame store's degraded fallback and still rides the Redis JSON
        # transport, so the async limit context must keep clipping it at
        # MAX_SELECT_RETURNED_ROWS (50k) — whole frames go over the object path instead.
        response = self._run_to_completion({"query": "select number from numbers(50001)", "limit": 2_000_000})
        self.assertEqual(response.status_code, 200, response.content)
        _columns, rows, _types = decode_arrow_stream(response.content)
        self.assertEqual(len(rows), 50_000)

    def test_object_delivery_redirects_to_a_team_scoped_presigned_frame(self):
        # The frame-store path end to end: delivery="object" routes to the materialize job,
        # the poll answers 302 with a presigned URL under this team's prefix, the URL serves
        # the frame without credentials, and the frame is NOT clipped at the 50k async
        # ceiling (the silent-truncation regression that motivated the object path). The
        # UUID column pins the type-normalization pass: ClickHouse's native Arrow output
        # would deliver it as 16 raw bytes (which broke the kernel's pandas/JSON handling);
        # the worker must DESCRIBE and stringify it before streaming.
        from posthog.storage import object_storage

        from products.notebooks.backend import frame_store

        frame_uuid = "018e0e7a-1111-2222-3333-444444444444"
        # Presign against the endpoint this process writes through, dropping the cached storage
        # client so the override applies — see test_frame_store.py for why both halves matter.
        with (
            self.settings(OBJECT_STORAGE_ENABLED=True, OBJECT_STORAGE_PUBLIC_ENDPOINT=settings.OBJECT_STORAGE_ENDPOINT),
            patch.object(object_storage, "_client", object_storage.UnavailableStorage()),
        ):
            self.addCleanup(self._delete_team_frames)
            response = self._run_to_completion(
                {
                    "query": f"select number, toUUID('{frame_uuid}') as uid from numbers(50001)",
                    "limit": 2_000_000,
                    "delivery": "object",
                }
            )
            self.assertEqual(response.status_code, 302, response.content)
            location = response["Location"]
            self.assertIn(f"/team_{self.team.id}/", location)
            self.assertIn(frame_store.FRAMES_PREFIX, location)
            keys = object_storage.list_objects(frame_store.team_prefix(self.team.id)) or []
            self.assertEqual(len(keys), 1)
            with urllib.request.urlopen(location) as download:  # deliberately credential-free
                columns, rows, _types = decode_arrow_stream(download.read())
        self.assertEqual(len(rows), 50_001)
        self.assertEqual(columns, ["number", "uid"])
        self.assertEqual(rows[0][1], frame_uuid)  # a string, not 16 bytes

    @parameterized.expand(
        [
            ("object_storage_unconfigured", False, True),
            ("user_not_in_rollout", True, False),
        ]
    )
    def test_object_delivery_falls_back_to_inline(self, _name, object_storage_enabled, in_rollout):
        # Either gate failing must degrade to the inline (Redis) path rather than hard-fail
        # the cell, and must write no object. The rollout case is the one that matters for
        # the flag: dropping that check would put every user's frames on object storage.
        from posthog.storage import object_storage

        from products.notebooks.backend import frame_store

        with self.settings(OBJECT_STORAGE_ENABLED=object_storage_enabled):
            with patch(
                "products.notebooks.backend.sql_v2_data_plane.is_frame_store_enabled",
                return_value=in_rollout,
            ):
                response = self._run_to_completion({"query": "select number from numbers(3)", "delivery": "object"})
            self.assertEqual(response.status_code, 200, response.content)
            _columns, rows, _types = decode_arrow_stream(response.content)
            self.assertEqual(len(rows), 3)
        # Checked with storage back on: the unconfigured client returns None for any prefix,
        # so asserting inside the block above would pass even if a frame had been written.
        with self.settings(OBJECT_STORAGE_ENABLED=True):
            self.assertIsNone(object_storage.list_objects(frame_store.team_prefix(self.team.id)))

    def test_object_delivery_failure_surfaces_error_and_stores_no_object(self):
        # An upload failure must reach the kernel as an error status, and no (partial or
        # stale) object may remain servable under the team prefix.
        from posthog.storage import object_storage

        from products.notebooks.backend import frame_store
        from products.notebooks.backend.temporal import frame_materialize

        with self.settings(OBJECT_STORAGE_ENABLED=True):
            with patch.object(frame_materialize.frame_store, "write_stream", side_effect=Exception("upload torn")):
                response = self._run_to_completion({"query": "select number from numbers(3)", "delivery": "object"})
            self.assertEqual(response.status_code, 400, response.content)
            self.assertTrue(response.json()["error"])
            self.assertIsNone(object_storage.list_objects(frame_store.team_prefix(self.team.id)))

    def test_identical_inflight_materializations_share_one_job(self):
        # Enqueue-time dedup: an impatient re-run of the same frame must join the running
        # job instead of stacking a second ClickHouse execution.
        from products.notebooks.backend.temporal import frame_materialize

        with self.settings(OBJECT_STORAGE_ENABLED=True):
            # Leave the job "running": the materialize body never executes, so the status
            # stays incomplete and the cache-key mapping stays registered.
            with patch.object(frame_materialize, "materialize_frame"):
                first = self._post({"query": "select 1", "delivery": "object"}, token=self._token())
                second = self._post({"query": "select 1", "delivery": "object"}, token=self._token())
                different = self._post({"query": "select 2", "delivery": "object"}, token=self._token())
        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(first.json()["query_id"], second.json()["query_id"])
        self.assertNotEqual(first.json()["query_id"], different.json()["query_id"])

    def test_notebook_materialize_context_prints_the_tier_ceiling(self):
        # The object path's row ceiling is the NOTEBOOK_MATERIALIZE tier: a 2M request must
        # clamp to 500k — not fall back to the 50k async ceiling (silent truncation, the
        # regression that got the first version of this context reverted) and not pass 2M
        # through to a transport tier we haven't validated yet.
        from posthog.hogql.constants import LimitContext
        from posthog.hogql.query import HogQLQueryExecutor

        executor = HogQLQueryExecutor(
            query="select number from numbers(10) limit 2000000",
            team=self.team,
            limit_context=LimitContext.NOTEBOOK_MATERIALIZE,
            pretty=False,
        )
        sql, _context = executor.generate_clickhouse_sql()
        self.assertIn("LIMIT 500000", sql)

    def _delete_team_frames(self):
        from posthog.storage import object_storage

        from products.notebooks.backend import frame_store

        with self.settings(OBJECT_STORAGE_ENABLED=True):
            keys = object_storage.list_objects(frame_store.team_prefix(self.team.id)) or []
            if keys:
                object_storage.delete_objects(keys)

    def test_execution_error_surfaces_through_status(self):
        # Valid syntax but fails at execution — the error must reach the sandbox via the poll.
        response = self._run_to_completion({"query": "select nonexistent_column from events"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertTrue(response.json()["error"])

    def test_status_rejects_bad_auth_and_unknown_query(self):
        self.assertEqual(self.client.get(f"{self.URL}deadbeef/").status_code, 401)
        self.assertEqual(self._get_status("deadbeef").status_code, 404)

    @parameterized.expand(
        [
            ("none", True, True, [], 403),
            ("viewer", True, True, [], 200),
            ("viewer_token_without_user", False, True, [], 403),
            # The kernel keeps the rows, so rows it can't be gated on are refused.
            ("viewer_token_without_kernel", True, False, [], 403),
            # A run stored before credential denials were recorded may come from any credential.
            ("viewer_run_without_recorded_denials", True, True, None, 403),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_data_plane.get_query_status")
    def test_trace_bearing_status_follows_the_tokens_user(
        self, access_level, with_user, with_kernel, recorded_denials, expected, mock_status
    ):
        set_tracing_access(self, "none" if access_level == "none" else "viewer")
        mock_status.return_value = _TRACE_STATUS
        token = mint_data_plane_token(
            self.notebook.short_id,
            self.team.id,
            self.user.id if with_user else None,
            str(self._kernel_run(recorded_denials).id) if with_kernel else None,
        )
        self.assertEqual(self._get_status("q1", token=token).status_code, expected)

    def _kernel_run(self, credential_denied_scopes: list[str] | None) -> NotebookNodeRun:
        runtime = KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            read_scopes=[],
        )
        with team_scope(self.team.id):
            return NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                node_id="py",
                node_type=NotebookNodeRun.NodeType.PYTHON,
                status=NotebookNodeRun.Status.RUNNING,
                kernel_runtime_id=runtime.id,
                credential_denied_scopes=credential_denied_scopes,
            )

    @parameterized.expand(
        [
            ("unmarked_object", [], 403),
            ("trace_object", ["read-scopes-recorded", "read-scope:tracing"], 403),
            ("plain_object", ["read-scopes-recorded"], 302),
        ]
    )
    @patch(
        "products.notebooks.backend.sql_v2_data_plane.frame_store.presign_get", return_value="https://s3.example.com/f"
    )
    @patch("products.notebooks.backend.sql_v2_data_plane.get_query_status")
    def test_object_status_is_served_only_on_recorded_scopes(self, _name, labels, expected, mock_status, _presign):
        set_tracing_access(self, "none")
        mock_status.return_value = SimpleNamespace(
            complete=True, error=False, error_message=None, labels=labels, results={"object_key": "k"}
        )
        self.assertEqual(self._get_status("q1").status_code, expected)

    def test_status_is_team_scoped(self):
        # A leaked query_id plus a token for another team must not read the result.
        response = self._post({"query": "select 1"}, token=self._token())
        query_id = response.json()["query_id"]
        other_team_token = mint_data_plane_token(self.notebook.short_id, self.team.id + 999, None)
        self.assertEqual(self._get_status(query_id, token=other_team_token).status_code, 404)

    def test_hogql_error_is_surfaced(self):
        response = self._post({"query": "select ceci n'est pas une query"}, token=self._token())
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.json()["error"])

    @parameterized.expand(
        [
            ("missing_token", None, 401),
            ("garbage_token", "not-a-token", 401),
        ]
    )
    def test_rejects_bad_auth(self, _name, token, expected_status):
        response = self._post({"query": "select 1"}, token=token)
        self.assertEqual(response.status_code, expected_status)

    def test_unknown_notebook_returns_404(self):
        response = self._post({"query": "select 1"}, token=self._token(short_id="nope999"))
        self.assertEqual(response.status_code, 404)

    @parameterized.expand(
        [
            # The wrapper nests the user's query as a subquery; these are the shapes
            # that break naive wrapping (inner LIMIT interacting with the outer one,
            # set queries that must stay parenthesized, and a trailing line comment that
            # would swallow the wrapper's closing paren without the newline).
            ("inner_limit_caps_before_outer", "select number from numbers(10) limit 4", 3, 2, [(2,), (3,)]),
            ("union_set_query", "select 1 as n union all select 2 as n", 10, 0, [(1,), (2,)]),
            ("trailing_line_comment", "select 1 as n -- top events", 10, 0, [(1,)]),
        ]
    )
    def test_query_shapes_survive_the_wrapper(self, _name, query, limit, offset, expected_rows):
        response = self._run_to_completion({"query": query, "limit": limit, "offset": offset})
        self.assertEqual(response.status_code, 200, response.content)
        _columns, rows, _types = decode_arrow_stream(response.content)
        self.assertEqual(sorted(rows), expected_rows)


class TestSQLV2RunContract(APIBaseTest):
    def test_dispatch_payload_drives_the_kernel_and_its_callback_round_trips(self):
        # Closes the seams the unit tests can't see: the dispatch payload's keys must
        # match what the kernel runner reads, the runner's envelope must satisfy the
        # callback serializer, and the callback token/URL minted at dispatch must be
        # accepted by the callback endpoint. A renamed payload or envelope key passes
        # every per-component test and breaks only here.
        notebook = Notebook.objects.create(team=self.team, short_id="nbctr01")
        with team_scope(self.team.id):
            run = NotebookNodeRun.objects.create(
                team=self.team,
                notebook=notebook,
                node_id="n1",
                status=NotebookNodeRun.Status.RUNNING,
                code="select 1",
            )
        KernelRuntime.objects.create(
            team=self.team,
            notebook=notebook,
            notebook_short_id=notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:1",
        )

        with (
            patch(
                "products.notebooks.backend.sql_v2._server_version",
                return_value=kernel_package_bytes_and_hash()[1],
            ),
            patch("products.notebooks.backend.sql_v2.requests.post") as mock_post,
        ):
            dispatch_sql_v2_run(notebook, self.user, run, "select 1")
        payload = mock_post.call_args.kwargs["json"]

        delivered: dict = {}
        with (
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                return_value=(["a"], [(1,)], [["a", "Int64"]]),
            ),
            patch.object(
                kernel_runner,
                "_post_callback",
                side_effect=lambda url, token, env: delivered.update({"url": url, "envelope": env}),
            ),
        ):
            kernel_runner.execute_run(payload)

        self.assertTrue(delivered["url"].endswith(f"/internal/notebooks/runs/{run.id}/result/"))
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": delivered["envelope"]}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {payload['callback_token']}",
        )
        self.assertEqual(response.status_code, 200, response.content)
        stored = NotebookNodeRun.objects.for_team(self.team.id).get(id=run.id)
        self.assertEqual(stored.status, NotebookNodeRun.Status.DONE)
        self.assertEqual(stored.envelope["first_page"], [[1]])
        self.assertEqual(stored.envelope["types"], [["a", "Int64"]])


class TestSQLV2KernelServerHTTP(SimpleTestCase):
    # The kernel HTTP layer (routing, auth wiring, async-run vs sync-page split) has no
    # other CI coverage — it only runs inside the sandbox. Loopback-only, stubbed runner.
    def test_routes_auth_and_dispatch(self):
        from products.notebooks.backend.sandbox.kernel import server as kernel_server

        original_config = dict(kernel_server._config)
        kernel_server._config.update({"secret": "test-secret", "version": "vtest"})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), kernel_server.KernelServerHandler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(path: str, token: str, token_header: str = "X-Command-Token"):
            # X-Command-Token is the primary transport; Authorization stays a fallback for
            # backends that predate the split (Authorization now carries Modal tunnel auth).
            token_value = f"Bearer {token}" if token_header == "Authorization" else token
            request = urllib.request.Request(
                f"{base}{path}",
                data=json.dumps({"run_id": "run-1"}).encode(),
                headers={token_header: token_value, "Content-Type": "application/json"},
                method="POST",
            )
            return urllib.request.urlopen(request, timeout=5)

        token = mint_command_token("test-secret", "run-1")
        try:
            with urllib.request.urlopen(f"{base}/health", timeout=5) as response:
                self.assertEqual(json.loads(response.read())["version"], "vtest")

            with self.assertRaises(urllib.error.HTTPError) as forged:
                post("/run", token="forged")
            self.assertEqual(forged.exception.code, 401)

            ran = threading.Event()
            with patch.object(kernel_server, "execute_run", side_effect=lambda _p: ran.set()):
                with post("/run", token=token) as response:
                    self.assertEqual(response.status, 202)
                self.assertTrue(ran.wait(5))  # the run must execute off the request thread

            # An older backend sends the command token as a bearer Authorization — the
            # fallback must keep verifying it while mixed versions roll out.
            ran.clear()
            with patch.object(kernel_server, "execute_run", side_effect=lambda _p: ran.set()):
                with post("/run", token=token, token_header="Authorization") as response:
                    self.assertEqual(response.status, 202)
                self.assertTrue(ran.wait(5))

            page = {"columns": ["a"], "types": [], "rows": [[1]], "has_more": False}
            with patch.object(kernel_server, "fetch_page", return_value=page):
                with post("/page", token=token) as response:
                    self.assertEqual(response.status, 200)  # pages are synchronous
                    self.assertEqual(json.loads(response.read())["rows"], [[1]])

            # /interrupt is run-scoped: the handler passes the payload's run_id through and
            # reports whether the run was known, so the backend can distinguish a delivered
            # interrupt from a noop.
            with patch.object(kernel_server, "request_interrupt", return_value=False) as mock_interrupt:
                with post("/interrupt", token=token) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())["known"], False)
                mock_interrupt.assert_called_once_with("run-1")

            with self.assertRaises(urllib.error.HTTPError) as unknown:
                post("/nope", token=token)
            self.assertEqual(unknown.exception.code, 404)
        finally:
            httpd.shutdown()
            httpd.server_close()
            kernel_server._config.clear()
            kernel_server._config.update(original_config)


class TestSQLV2KernelPackage(SimpleTestCase):
    def test_arrow_contract_round_trip(self):
        # Where backend encoding and kernel decoding actually meet: duplicate column
        # names must survive, a mixed-type column falls back to strings, and the
        # declared HogQL types ride through as schema metadata.
        columns = ["value", "value", "mixed"]
        rows = [(1, "a", 1), (2, "b", "two")]
        types = [["value", "Int64"], ["value", "String"], ["mixed", "String"]]
        decoded_columns, decoded_rows, decoded_types = decode_arrow_stream(_rows_to_arrow_bytes(columns, rows, types))
        self.assertEqual(decoded_columns, columns)
        self.assertEqual(decoded_rows, [(1, "a", "1"), (2, "b", "two")])
        self.assertEqual(decoded_types, types)

    def test_types_fall_back_to_arrow_schema_without_metadata(self):
        columns, rows = ["n", "s"], [(1, "a")]
        _cols, _rows, types = decode_arrow_stream(_rows_to_arrow_bytes(columns, rows))
        self.assertEqual(types, [["n", "Int64"], ["s", "String"]])

    def test_envelope_cells_are_json_safe(self):
        result = kernel_envelope.from_columns_and_rows(
            ["ts", "nan", "blob"],
            [(datetime.datetime(2026, 7, 3, 12, 0), math.nan, b"bytes")],
        )
        json.dumps(result)  # a NaN or datetime here would make the callback body unparseable
        self.assertEqual(result["first_page"], [["2026-07-03T12:00:00", None, "bytes"]])
        self.assertEqual(result["row_count"], 1)

    def test_runner_delivers_error_callback_when_fetch_fails(self):
        # A failed fetch must still produce a callback — otherwise the run hangs until the watchdog.
        payload = {
            "run_id": "r1",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "cbt",
            "data_plane_url": "http://backend/dp",
            "data_plane_token": "dpt",
        }
        delivered = {}
        with (
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: delivered.update(env)),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                side_effect=DataPlaneError("no such table"),
            ),
        ):
            kernel_runner.execute_run(payload)
        self.assertEqual(delivered["status"], "error")
        self.assertEqual(delivered["error"], "no such table")

    def _run_and_cache(self, run_id: str, rows_returned: int, cache_limit: int = 300):
        payload = {
            "run_id": run_id,
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "t",
            "data_plane_url": "u",
            "data_plane_token": "t",
            "page_limit": 50,
            "cache_limit": cache_limit,
        }
        mock_fetch = patch(
            "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
            return_value=(["n"], [(i,) for i in range(rows_returned)], [["n", "Int64"]]),
        )
        with mock_fetch as fetch:
            result = kernel_runner._build_envelope(payload)
        return payload, result, fetch

    def test_pages_within_the_cache_never_requery(self):
        # The whole point of the cache: paging must not re-run the query on ClickHouse.
        payload, result, _ = self._run_and_cache("r-cache-1", rows_returned=301)
        self.assertEqual(len(result["first_page"]), 50)
        self.assertTrue(result["has_more"])
        with patch("products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page") as fetch:
            page = kernel_runner.fetch_page({**payload, "offset": 250, "limit": 50})
        fetch.assert_not_called()
        self.assertEqual(page["rows"][0], [250])
        self.assertEqual(len(page["rows"]), 50)
        self.assertTrue(page["has_more"])  # cache is incomplete — more rows exist beyond it

    def test_page_beyond_incomplete_cache_falls_back_to_requery(self):
        payload, _result, _ = self._run_and_cache("r-cache-2", rows_returned=301)
        with patch(
            "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
            return_value=(["n"], [(i,) for i in range(10)], [["n", "Int64"]]),
        ) as fetch:
            kernel_runner.fetch_page({**payload, "offset": 290, "limit": 50})
        self.assertEqual(fetch.call_args.kwargs["offset"], 290)

    def test_complete_cache_reports_no_more_rows(self):
        payload, result, _ = self._run_and_cache("r-cache-3", rows_returned=120)
        self.assertTrue(result["has_more"])  # 120 rows > the 50-row first page
        with patch("products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page") as fetch:
            page = kernel_runner.fetch_page({**payload, "offset": 100, "limit": 50})
        fetch.assert_not_called()
        self.assertEqual(len(page["rows"]), 20)
        self.assertFalse(page["has_more"])

    @parameterized.expand(
        [
            ("more_rows_exist", 6, True, 5),  # limit+1 rows came back → has_more, trimmed to limit
            ("exact_page", 5, False, 5),
            ("short_page", 2, False, 2),
        ]
    )
    def test_fetch_page_has_more_via_limit_plus_one(self, _name, rows_returned, expected_has_more, expected_rows):
        payload = {"code": "select 1", "data_plane_url": "u", "data_plane_token": "t", "offset": 10, "limit": 5}
        with patch(
            "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
            return_value=(["n"], [(i,) for i in range(rows_returned)], [["n", "Int64"]]),
        ) as mock_fetch:
            page = kernel_runner.fetch_page(payload)
        self.assertEqual(mock_fetch.call_args.kwargs["limit"], 6)  # fetches limit+1
        self.assertEqual(mock_fetch.call_args.kwargs["offset"], 10)
        self.assertEqual(page["has_more"], expected_has_more)
        self.assertEqual(len(page["rows"]), expected_rows)

    def test_interrupt_mid_fetch_delivers_an_interrupted_callback(self):
        # The registry must be live while the fetch waits: an /interrupt arriving mid-fetch
        # has to be known, abort the wait, and turn the callback into `interrupted`.
        payload = {
            "run_id": "r-int-1",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "cbt",
            "data_plane_url": "http://backend/dp",
            "data_plane_token": "dpt",
        }
        delivered: dict = {}
        interrupt_known: list[bool] = []

        def fetch_then_interrupted(*args, **kwargs):
            interrupt_known.append(kernel_runner.request_interrupt("r-int-1"))
            raise DataPlaneInterrupted("Run interrupted.")

        with (
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: delivered.update(env)),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                side_effect=fetch_then_interrupted,
            ),
        ):
            kernel_runner.execute_run(payload)
        self.assertEqual(interrupt_known, [True])
        self.assertEqual(delivered["status"], "interrupted")
        self.assertEqual(delivered["error"], "Run interrupted.")
        # The run must be unregistered once finished: a later interrupt is unknown.
        self.assertFalse(kernel_runner.request_interrupt("r-int-1"))

    def test_real_error_racing_the_interrupt_keeps_its_message(self):
        # A genuine failure that completes just as the user cancels must not be
        # relabeled `interrupted` — the UI would lose the actual error.
        payload = {
            "run_id": "r-int-3",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "cbt",
            "data_plane_url": "http://backend/dp",
            "data_plane_token": "dpt",
        }
        delivered: dict = {}

        def fail_after_interrupt(*args, **kwargs):
            kernel_runner.request_interrupt("r-int-3")
            raise DataPlaneError("no such table")

        with (
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: delivered.update(env)),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                side_effect=fail_after_interrupt,
            ),
        ):
            kernel_runner.execute_run(payload)
        self.assertEqual(delivered["status"], "error")
        self.assertEqual(delivered["error"], "no such table")

    def test_duplicate_run_for_an_in_flight_run_is_dropped(self):
        # A backend /run retry while the first thread still runs must not clobber the
        # cancel state: the duplicate posts no callback and the original stays interruptible.
        payload = {
            "run_id": "r-dup-1",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "cbt",
            "data_plane_url": "http://backend/dp",
            "data_plane_token": "dpt",
        }
        callbacks: list[dict] = []
        dispatched: list[bool] = []

        def fetch_with_duplicate_dispatch(*args, **kwargs):
            if not dispatched:
                dispatched.append(True)
                kernel_runner.execute_run(dict(payload))  # the retry, arriving mid-run
                self.assertTrue(kernel_runner.request_interrupt("r-dup-1"))  # original still registered
            raise DataPlaneInterrupted("Run interrupted.")

        with (
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: callbacks.append(env)),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                side_effect=fetch_with_duplicate_dispatch,
            ),
        ):
            kernel_runner.execute_run(payload)
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(callbacks[0]["status"], "interrupted")
        # The finished run is unregistered — a fresh retry may now run.
        self.assertFalse(kernel_runner.request_interrupt("r-dup-1"))

    def test_completed_run_stays_ok_when_the_interrupt_races_it(self):
        # An interrupt that lands as the fetch completes must not discard a real result.
        payload = {
            "run_id": "r-int-2",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "cbt",
            "data_plane_url": "http://backend/dp",
            "data_plane_token": "dpt",
        }
        delivered: dict = {}

        def fetch_and_interrupt(*args, **kwargs):
            kernel_runner.request_interrupt("r-int-2")
            return (["n"], [(1,)], [["n", "Int64"]])

        with (
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: delivered.update(env)),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                side_effect=fetch_and_interrupt,
            ),
        ):
            kernel_runner.execute_run(payload)
        self.assertEqual(delivered["status"], "ok")
        self.assertEqual(delivered["first_page"], [[1]])

    def test_data_plane_poll_aborts_when_the_cancel_event_fires(self):
        # Without the in-loop cancel check, an interrupted HogQL run keeps a thread polling
        # for the full 180s budget and the interrupt does nothing for SQL cells.
        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        class _FakeResponse(io.BytesIO):
            def __init__(self, body: bytes):
                super().__init__(body)
                self.headers = {"Content-Type": "application/json"}

            def __exit__(self, *args):
                return False

        cancel_event = threading.Event()

        def fake_urlopen(request, timeout=None):
            if request.full_url.endswith("/dp"):
                return _FakeResponse(b'{"query_id": "q1"}')
            cancel_event.set()  # the interrupt lands while the query is still running
            return _FakeResponse(b'{"status": "running"}')

        with patch.object(kernel_data_plane.urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(DataPlaneInterrupted):
                kernel_data_plane.fetch_query_page(
                    "http://backend/dp", "t", "select 1", limit=5, cancel_event=cancel_event
                )

    def test_kernel_polls_until_the_arrow_result_arrives(self):
        # The kernel must follow the enqueue → poll protocol: accept the 202 query_id,
        # keep polling through "running" responses, and decode the eventual Arrow 200.
        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        class _FakeResponse(io.BytesIO):
            def __init__(self, content_type: str, body: bytes):
                super().__init__(body)
                self.headers = {"Content-Type": content_type}

            def __exit__(self, *args):
                return False  # keep readable after the with-block, like a drained HTTP response

        arrow_bytes = _rows_to_arrow_bytes(["n"], [(7,)], [["n", "Int64"]])
        responses = iter(
            [
                _FakeResponse("application/json", b'{"query_id": "q1"}'),
                _FakeResponse("application/json", b'{"status": "running"}'),
                _FakeResponse("application/vnd.apache.arrow.stream", arrow_bytes),
            ]
        )
        polled_urls: list[str] = []

        def fake_urlopen(request, timeout=None):
            polled_urls.append(request.full_url)
            return next(responses)

        with (
            patch.object(kernel_data_plane.urllib.request, "urlopen", side_effect=fake_urlopen),
            # The poll goes through the no-redirect opener (302s become presigned fetches).
            patch.object(kernel_data_plane._no_redirect_opener, "open", side_effect=fake_urlopen),
            patch.object(kernel_data_plane.time, "sleep"),
        ):
            columns, rows, _types = kernel_data_plane.fetch_query_page("http://backend/dp", "t", "select 1", limit=5)
        self.assertEqual((columns, rows), (["n"], [(7,)]))
        self.assertEqual(polled_urls[1:], ["http://backend/dp/q1/", "http://backend/dp/q1/"])

    def test_materialize_follows_the_302_without_forwarding_credentials(self):
        # Object delivery: the poll's 302 must be fetched as a fresh, credential-free
        # request. urllib's default redirect handling re-sends every header — shipping the
        # data-plane bearer token to the object-store host (and S3 rejects a request that
        # carries both header auth and presigned query auth).
        import email.message

        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        arrow_bytes = _rows_to_arrow_bytes(["n"], [(1,), (2,)], [["n", "Int64"]])
        presigned_url = "http://frame-store.local/frames/team_1/nb/hash.arrow?X-Amz-Signature=abc"
        download_requests: list[Any] = []

        class _FakeResponse(io.BytesIO):
            def __init__(self, content_type: str, body: bytes):
                super().__init__(body)
                self.headers = {"Content-Type": content_type}

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            if request.full_url.startswith("http://frame-store.local/"):
                download_requests.append(request)
                return _FakeResponse("application/vnd.apache.arrow.stream", arrow_bytes)
            return _FakeResponse("application/json", b'{"query_id": "q1"}')

        def fake_poll_open(request, timeout=None):
            headers = email.message.Message()
            headers["Location"] = presigned_url
            raise urllib.error.HTTPError(request.full_url, 302, "Found", headers, None)

        import os
        import tempfile

        import pyarrow as pa

        with tempfile.TemporaryDirectory() as directory:
            dest = os.path.join(directory, "df.arrow")
            with (
                patch.object(kernel_data_plane.urllib.request, "urlopen", side_effect=fake_urlopen),
                patch.object(kernel_data_plane._no_redirect_opener, "open", side_effect=fake_poll_open),
            ):
                materialized = kernel_data_plane.materialize_query_to_file(
                    "http://backend/dp", "secret-token", "select 1", dest, limit=1000
                )
            self.assertEqual(materialized.row_count, 2)
            self.assertEqual(pa.ipc.open_file(pa.memory_map(dest)).read_all().num_rows, 2)

        (download,) = download_requests
        self.assertEqual(download.full_url, presigned_url)
        self.assertFalse(download.has_header("Authorization"))
        # The surfaced source is a bearer secret truncated to a host-only preview: it must
        # never carry the signature query parameters.
        self.assertEqual(materialized.source, presigned_url[:30])
        self.assertNotIn("X-Amz-Signature", materialized.source or "")

    def test_a_failure_after_the_accept_keeps_the_transport_it_was_served_by(self):
        # The transport is only known from the accept body, and everything below the poll
        # raises without it. If the failure path drops it, every failed run is recorded as
        # delivery="none" and the per-transport failure ratio only ever counts successes.
        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        class _FakeResponse(io.BytesIO):
            def __init__(self, content_type: str, body: bytes):
                super().__init__(body)
                self.headers = {"Content-Type": content_type}

            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=None):
            return _FakeResponse("application/json", b'{"query_id": "q1", "delivery": "object_relay"}')

        def fake_poll_open(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 500, "Boom", email.message.Message(), None)

        with (
            patch.object(kernel_data_plane.urllib.request, "urlopen", side_effect=fake_urlopen),
            patch.object(kernel_data_plane._no_redirect_opener, "open", side_effect=fake_poll_open),
            tempfile.TemporaryDirectory() as directory,
        ):
            with self.assertRaises(kernel_data_plane.DataPlaneError) as caught:
                kernel_data_plane.materialize_query_to_file(
                    "http://backend/dp", "t", "select 1", os.path.join(directory, "df.arrow"), limit=1000
                )
        self.assertEqual(caught.exception.delivery, "object_relay")

    def test_a_failure_before_the_accept_has_no_transport_to_report(self):
        # Nothing chose a transport yet, so the run belongs in the unlabeled bucket rather
        # than being attributed to whichever transport it would have used.
        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        def fake_urlopen(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 400, "Bad query", email.message.Message(), None)

        with (
            patch.object(kernel_data_plane.urllib.request, "urlopen", side_effect=fake_urlopen),
            tempfile.TemporaryDirectory() as directory,
        ):
            with self.assertRaises(kernel_data_plane.DataPlaneError) as caught:
                kernel_data_plane.materialize_query_to_file(
                    "http://backend/dp", "t", "select 1", os.path.join(directory, "df.arrow"), limit=1000
                )
        self.assertIsNone(caught.exception.delivery)

    def test_tarball_contains_the_package(self):
        package, version = kernel_package_bytes_and_hash()
        with tarfile.open(fileobj=io.BytesIO(package), mode="r:gz") as tar:
            names = tar.getnames()
        self.assertIn("nb_kernel/server.py", names)
        self.assertIn("nb_kernel/__init__.py", names)
        self.assertEqual(len(version), 16)


class TestSQLV2PythonNodeRun(SimpleTestCase):
    def test_materialize_query_writes_a_readable_arrow_file(self):
        # Journey 4 materialization: the server streams a CH result to a local Arrow *file* the
        # kernel later mmaps. It must be an IPC file (open_file), and the temp must be renamed away.
        import os
        import tempfile

        import pyarrow as pa

        from products.notebooks.backend.sandbox.kernel import data_plane as kernel_data_plane

        arrow_bytes = _rows_to_arrow_bytes(["id", "v"], [(1, 10), (2, 20)], [["id", "Int64"], ["v", "Int64"]])

        class _FakeResponse(io.BytesIO):
            def __init__(self, body: bytes):
                super().__init__(body)
                self.headers = {"Content-Type": "application/vnd.apache.arrow.stream"}

            def __exit__(self, *args):
                return False

        with tempfile.TemporaryDirectory() as directory:
            dest = os.path.join(directory, "df.arrow")
            with patch.object(
                kernel_data_plane.urllib.request,
                "urlopen",
                side_effect=lambda request, timeout=None: _FakeResponse(arrow_bytes),
            ):
                materialized = kernel_data_plane.materialize_query_to_file(
                    "http://backend/dp", "t", "select 1", dest, limit=1000
                )
            self.assertEqual(materialized.row_count, 2)
            self.assertIsNone(materialized.source)  # inline body — no presigned source to surface
            table = pa.ipc.open_file(pa.memory_map(dest)).read_all()
            self.assertEqual(table.num_rows, 2)
            self.assertEqual(table.column_names, ["id", "v"])
            self.assertFalse(os.path.exists(dest + ".partial"))

    @parameterized.expand([("python_node", "python"), ("duckdb_node", "duckdb")])
    def test_execute_run_routes_kernel_nodes_to_the_executor(self, _name, node_type):
        result_envelope = {"status": "ok", "columns": ["a"]}
        delivered: dict = {}
        payload = {
            "run_id": f"r-{node_type}",
            "node": {"type": node_type, "code": "1 + 1"},
            "callback_url": "http://backend/cb",
            "callback_token": "t",
        }
        with (
            patch.object(kernel_runner, "_run_kernel_node", return_value=result_envelope) as run_kernel,
            patch.object(kernel_runner, "_post_callback", side_effect=lambda url, token, env: delivered.update(env)),
        ):
            kernel_runner.execute_run(payload)
        run_kernel.assert_called_once()
        self.assertEqual(delivered["status"], "ok")

    def test_result_store_pages_a_stored_frame(self):
        # Kernel-node results page by slicing the on-disk Arrow frame — offsets, bounds and
        # has_more must match what the paging UI expects from the data-plane path.
        import os
        import tempfile

        import pyarrow as pa

        from products.notebooks.backend.sandbox.kernel import result_store

        result_id = "6f8ec2f4-3f42-4b0e-9a2e-5f5b1c9d0a11"
        with tempfile.TemporaryDirectory() as tmp:
            table = pa.table({"id": list(range(10))})
            with pa.OSFile(os.path.join(tmp, f"{result_id}.arrow"), "wb") as sink:
                with pa.ipc.new_file(sink, table.schema) as writer:
                    writer.write_table(table)
            page = result_store.read_page(result_id, offset=4, limit=3, results_dir=tmp)
            self.assertEqual(page["columns"], ["id"])
            self.assertEqual(page["rows"], [[4], [5], [6]])
            self.assertTrue(page["has_more"])
            last = result_store.read_page(result_id, offset=8, limit=5, results_dir=tmp)
            self.assertEqual(last["rows"], [[8], [9]])
            self.assertFalse(last["has_more"])

    @parameterized.expand(
        [
            ("path_traversal_id", "../../etc/passwd"),
            # Valid UUID whose frame was lost with the sandbox disk.
            ("missing_frame", "00000000-0000-0000-0000-000000000000"),
        ]
    )
    def test_result_store_rejects_unusable_result_ids(self, _name, result_id):
        import tempfile

        from products.notebooks.backend.sandbox.kernel import result_store

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(result_store.ResultStoreError):
                result_store.read_page(result_id, offset=0, limit=10, results_dir=tmp)

    def test_execute_run_keeps_hogql_nodes_off_the_kernel(self):
        # A pure-HogQL node must stay on the capped data-plane fetch — never spin up the kernel.
        payload = {
            "run_id": "r-hogql",
            "code": "select 1",
            "callback_url": "http://backend/cb",
            "callback_token": "t",
            "data_plane_url": "u",
            "data_plane_token": "t",
        }
        with (
            patch.object(kernel_runner, "_run_kernel_node") as run_kernel,
            patch.object(kernel_runner, "_post_callback"),
            patch(
                "products.notebooks.backend.sandbox.kernel.data_plane.fetch_query_page",
                return_value=(["n"], [(1,)], [["n", "Int64"]]),
            ),
        ):
            kernel_runner.execute_run(payload)
        run_kernel.assert_not_called()


class TestSQLV2NodeRunMetrics(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbmet01")

    def _create_run(self, **overrides) -> NotebookNodeRun:
        with team_scope(self.team.id):
            return NotebookNodeRun.objects.create(
                team=self.team,
                notebook=self.notebook,
                user=self.user,
                node_id=overrides.pop("node_id", "node-1"),
                status=overrides.pop("status", NotebookNodeRun.Status.RUNNING),
                **overrides,
            )

    def _histogram_count(self, labels: dict[str, str]) -> float:
        from prometheus_client import REGISTRY

        return REGISTRY.get_sample_value("posthog_notebooks_node_run_seconds_count", labels) or 0.0

    @parameterized.expand(
        [
            ("ok", "done"),
            ("interrupted", "interrupted"),
            ("error", "failed"),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_callback_reports_the_run_with_its_outcome(self, envelope_status, expected_outcome, mock_report):
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        labels = {"node_type": "hogql", "outcome": expected_outcome, "delivery": "object_relay"}
        before = self._histogram_count(labels)
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps(
                {
                    "envelope": {
                        "status": envelope_status,
                        "row_count": 3,
                        "delivery": "object_relay",
                        "timings": {"input_wait_s": 1.5, "exec_s": 0.4, "sandbox_total_s": 2.0},
                    }
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        mock_report.assert_called_once()
        event, properties = mock_report.call_args[0]
        self.assertEqual(event, "notebook node run completed")
        self.assertIs(properties["$update_person_last_seen_at"], False)
        self.assertEqual(mock_report.call_args.kwargs["user"], self.user)
        self.assertEqual(properties["outcome"], expected_outcome)
        self.assertEqual(properties["notebook_short_id"], "nbmet01")
        self.assertEqual(properties["node_type"], "hogql")
        self.assertEqual(properties["row_count"], 3)
        self.assertEqual(properties["delivery"], "object_relay")
        self.assertEqual(properties["input_wait_seconds"], 1.5)
        self.assertEqual(properties["exec_seconds"], 0.4)
        self.assertEqual(properties["sandbox_total_seconds"], 2.0)
        self.assertGreaterEqual(properties["duration_seconds"], 0)
        # $groups must come from the run's own team, not the user's currently active project.
        self.assertEqual(mock_report.call_args.kwargs["team"].id, self.team.id)
        after = self._histogram_count(labels)
        self.assertEqual(after, before + 1)

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_redelivered_callback_reports_the_run_once(self, mock_report):
        # The callback deliberately upserts on re-delivery; without the was-running guard a
        # retried POST would double-count every run in the dashboard's headline metric.
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        for _ in range(2):
            self.client.post(
                f"/internal/notebooks/runs/{run.id}/result/",
                data=json.dumps({"envelope": {"status": "ok"}}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
        self.assertEqual(mock_report.call_count, 1)

    @parameterized.expand(
        [
            ("done", NotebookNodeRun.Status.DONE, None, "done"),
            ("failed", NotebookNodeRun.Status.FAILED, None, "failed"),
            ("watchdog_timeout", NotebookNodeRun.Status.FAILED, "timed_out", "timed_out"),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_direct_lane_finish_reports_the_winning_transition(
        self, _name, status, outcome_override, expected_outcome, mock_report
    ):
        from products.notebooks.backend.sql_v2_runs import finish_node_run

        run = self._create_run()
        finish_node_run(run, status, error=None, outcome=outcome_override)
        mock_report.assert_called_once()
        event, properties = mock_report.call_args[0]
        self.assertEqual(event, "notebook node run completed")
        self.assertIs(properties["$update_person_last_seen_at"], False)
        self.assertEqual(properties["outcome"], expected_outcome)

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_direct_lane_finish_does_not_report_a_lost_transition(self, mock_report):
        # A poller that loses the RUNNING -> terminal race (e.g. to an interrupt) must not
        # add a second sample for the same run.
        from products.notebooks.backend.sql_v2_runs import finish_node_run

        run = self._create_run(status=NotebookNodeRun.Status.INTERRUPTED)
        finish_node_run(run, NotebookNodeRun.Status.DONE, error=None)
        mock_report.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_direct_run_reports_queued_and_clickhouse_phases(self, mock_report):
        # The "why was it slow: queue wait vs ClickHouse" split rides QueryStatus into the
        # envelope; if the attach (or a QueryStatus field) silently changes, the phase
        # decomposition disappears from every dashboard while the run still completes.
        run_url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/run/"
        response = self.client.post(run_url, data={"node_id": "n1", "code": "select 1 as a"}, format="json")
        self.assertEqual(response.status_code, 200)
        run_id = response.json()["run_id"]
        body = self.client.get(
            f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/runs/{run_id}/"
        ).json()
        self.assertEqual(body["status"], NotebookNodeRun.Status.DONE)

        mock_report.assert_called_once()
        _event, properties = mock_report.call_args[0]
        self.assertEqual(properties["outcome"], "done")
        self.assertGreaterEqual(properties["queued_seconds"], 0)
        self.assertGreaterEqual(properties["clickhouse_seconds"], 0)

    @parameterized.expand(
        [
            ("still_running_fails", NotebookNodeRun.Status.RUNNING, NotebookNodeRun.Status.FAILED, 1),
            ("completed_run_is_kept", NotebookNodeRun.Status.DONE, NotebookNodeRun.Status.DONE, 0),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_mark_failed_activity_never_overwrites_a_completed_run(
        self, _name, initial_status, expected_status, expected_reports, mock_report
    ):
        # Dispatch retries can exhaust after a late callback already completed the run; the
        # stale FAILED must neither clobber the real outcome nor report a second transition.
        run = self._create_run(status=initial_status)
        mark_sql_v2_run_failed_activity(
            SQLV2RunInput(run_id=str(run.id), notebook_short_id=self.notebook.short_id, team_id=self.team.id)
        )
        run.refresh_from_db()
        self.assertEqual(run.status, expected_status)
        self.assertEqual(mock_report.call_count, expected_reports)

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_forged_envelope_timings_are_clamped(self, mock_report):
        # The envelope comes from the sandbox, where user code can forge it; a JSON-legal
        # 1e300 must not poison the shared histogram sums. Phases are sub-spans of the run,
        # so the backend-measured duration (plus slack) is the ceiling.
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "timings": {"exec_s": 1e300, "input_wait_s": 0.2}}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        properties = mock_report.call_args[0][1]
        self.assertLessEqual(properties["exec_seconds"], 120)  # clamped to duration + slack
        self.assertEqual(properties["input_wait_seconds"], 0.2)  # honest values pass through

    @parameterized.expand(
        [
            ("garbage_values", {"exec_s": "n/a", "input_wait_s": None, "nested": {"x": 1}}),
            ("not_a_dict", "n/a"),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_malformed_envelope_timings_never_strand_the_run(self, _name, timings, mock_report):
        # The callback is fire-and-forget from the sandbox: a 400 is swallowed like a
        # network error and never retried, so a forged/garbage timings shape failing
        # serializer validation would leave the run RUNNING forever.
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "timings": timings}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        run.refresh_from_db()
        self.assertEqual(run.status, NotebookNodeRun.Status.DONE)
        properties = mock_report.call_args[0][1]
        self.assertNotIn("exec_seconds", properties)

    @parameterized.expand(
        [
            ("forged_string", "'; drop--"),
            ("unknown_mode", "object_something_new"),
            ("not_a_string", 17),
        ]
    )
    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_an_unrecognized_delivery_never_becomes_a_metric_label(self, _name, delivery, mock_report):
        # The envelope is built inside the sandbox, where user code can forge it, and
        # `delivery` becomes a Prometheus label. Anything outside the known transports must
        # collapse to "none" rather than minting a new time series per forged value.
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok", "delivery": delivery}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_report.call_args[0][1]["delivery"], "none")
        self.assertEqual(self._histogram_count({"node_type": "hogql", "outcome": "done", "delivery": delivery}), 0.0)

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action")
    def test_completed_event_survives_a_hard_deleted_user(self, mock_report):
        # run.user is db_constraint=False/DO_NOTHING: a hard-deleted user leaves a dangling
        # id and descriptor access raises. The event must fall back to team attribution
        # instead of silently vanishing inside the recorder's broad except.
        from products.notebooks.backend.sql_v2_runs import finish_node_run

        run = self._create_run()
        User.objects.filter(id=self.user.id).delete()
        finish_node_run(run, NotebookNodeRun.Status.DONE, error=None)
        mock_report.assert_called_once()
        self.assertIsNone(mock_report.call_args.kwargs["user"])
        self.assertEqual(mock_report.call_args.kwargs["team"].id, self.team.id)

    @patch("products.notebooks.backend.sql_v2_metrics.report_user_or_team_action", side_effect=RuntimeError("boom"))
    def test_metrics_failure_never_fails_the_callback(self, _mock_report):
        run = self._create_run()
        token = mint_callback_token(str(run.id), self.team.id)
        response = self.client.post(
            f"/internal/notebooks/runs/{run.id}/result/",
            data=json.dumps({"envelope": {"status": "ok"}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            NotebookNodeRun.objects.for_team(self.team.id).get(id=run.id).status, NotebookNodeRun.Status.DONE
        )


class TestSQLV2RunWithNotebookVariables(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbvars01")
        self.run_url = f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/sql_v2/run/"

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_sql_run_stores_the_query_with_its_variables_bound(self, _mock_enqueue):
        # The stored code is what the direct lane executes and what paging re-queries, so an
        # unbound placeholder here reaches ClickHouse and fails the run.
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "n1",
                "code": "select {country} as country",
                "variables": [{"name": "country", "type": "string", "value": "US"}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertIn("'US'", run.code)
        self.assertNotIn("{country}", run.code)

    @parameterized.expand([("relative", "-7d"), ("relative_boundary", "mStart"), ("not_a_date", "yesterday")])
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_date_variable_must_be_an_absolute_date(self, _name, value, mock_enqueue):
        # The editor's picker only writes absolute dates, and a relative one would re-resolve
        # against the clock on every state read, leaving the cell stale forever.
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "n1",
                "code": "select {since} as since",
                "variables": [{"name": "since", "type": "date", "value": value}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("absolute date", str(response.json()))
        mock_enqueue.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_reading_an_undeclared_variable_is_a_400(self, mock_enqueue):
        response = self.client.post(
            self.run_url,
            data={"node_id": "n1", "code": "select {country} as country", "variables": []},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not a notebook variable", response.json()["detail"])
        mock_enqueue.assert_not_called()

    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    def test_a_python_run_carries_the_variables_to_the_kernel_unsubstituted(self, mock_start):
        # Python reads them as globals, so the code must reach the kernel untouched with the
        # values alongside it — substituting into Python source would be a different feature.
        code = "print(country)"
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "p1",
                "code": code,
                "node_type": "python",
                "variables": [
                    {"name": "country", "type": "string", "value": "US"},
                    {"name": "days", "type": "number", "value": 30},
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(run.code, code)
        self.assertEqual(mock_start.call_args.args[0].variables, {"country": "US", "days": 30})
        self.assertEqual(run.bound_variables, mock_start.call_args.args[0].variables)

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_run_without_variables_is_unchanged(self, _mock_enqueue):
        response = self.client.post(self.run_url, data={"node_id": "n1", "code": "select 1"}, format="json")
        self.assertEqual(response.status_code, 200)
        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=response.json()["run_id"])
        self.assertEqual(run.code, "select 1")

    @patch("products.notebooks.backend.sql_v2_dispatch.get_direct_connection_source")
    @patch("products.notebooks.backend.sql_v2_dispatch.start_sql_v2_run_workflow")
    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_raw_connection_query_refuses_variables(self, mock_enqueue, mock_start, mock_source) -> None:
        # Quote doubling is not a safe escape on every engine a connection can point at, so the
        # dispatch is refused rather than run with a hand-rolled literal.
        mock_source.return_value = object()
        response = self.client.post(
            self.run_url,
            data={
                "node_id": "n1",
                "code": "select * from t where c = {country}",
                "connection_id": "018e0e7a-9999-8888-7777-666666666666",
                "send_raw_query": True,
                "variables": [{"name": "country", "type": "string", "value": "US"}],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400, response.json())
        self.assertIn("raw query", response.json()["detail"])
        mock_enqueue.assert_not_called()
        mock_start.assert_not_called()


class TestNotebookRunUniqueness(APIBaseTest):
    def test_a_second_running_row_for_one_notebook_is_refused(self) -> None:
        # The partial unique constraint is what stops two orchestrators driving the same
        # notebook at once, so a dropped condition must fail here rather than in production.
        notebook = Notebook.objects.create(team=self.team, short_id="nbrun01")
        with team_scope(self.team.id):
            NotebookRun.objects.create(team=self.team, notebook=notebook, trigger=NotebookRun.Trigger.UI)
            with self.assertRaises(IntegrityError), transaction.atomic():
                NotebookRun.objects.create(team=self.team, notebook=notebook, trigger=NotebookRun.Trigger.MCP)

    def test_a_finished_run_leaves_room_for_the_next_one(self) -> None:
        notebook = Notebook.objects.create(team=self.team, short_id="nbrun02")
        with team_scope(self.team.id):
            first = NotebookRun.objects.create(team=self.team, notebook=notebook, trigger=NotebookRun.Trigger.UI)
            first.status = NotebookRun.Status.DONE
            first.save(update_fields=["status"])
            NotebookRun.objects.create(team=self.team, notebook=notebook, trigger=NotebookRun.Trigger.UI)


class TestDispatchNodeRunDirectly(APIBaseTest):
    """`dispatch_node_run` is the seam the whole-notebook orchestrator calls, so these cover
    the two parts of its contract no HTTP request can reach: the view always pairs a notebook
    with its own team, and never sets `notebook_run_id`."""

    def setUp(self) -> None:
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbdisp01")

    def _request(self, **overrides: Any) -> NodeRunRequest:
        return NodeRunRequest(
            node_id="n1",
            node_type="hogql",
            code="select 1",
            output_name="df",
            refs={},
            variables=[],
            **overrides,
        )

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_the_notebook_run_link_reaches_the_row(self, _mock_enqueue: MagicMock) -> None:
        # The status endpoint joins on this column, and only the orchestrator ever sets it.
        notebook_run_id = uuid7()
        with team_scope(self.team.id):
            NotebookRun.objects.create(
                id=notebook_run_id, team=self.team, notebook=self.notebook, trigger=NotebookRun.Trigger.UI
            )

        with team_scope(self.team.id):
            dispatch = dispatch_node_run(
                self.notebook, self.user, self.team, self._request(notebook_run_id=notebook_run_id)
            )

        run = NotebookNodeRun.objects.for_team(self.team.id).get(id=dispatch.run_id)
        self.assertEqual(run.notebook_run_id, notebook_run_id)

    @patch("products.notebooks.backend.sql_v2_dispatch.enqueue_direct_run")
    def test_a_notebook_from_another_team_is_refused(self, mock_enqueue: MagicMock) -> None:
        # The row stores team and notebook as separate columns, so a caller that paired them
        # wrong would file a run under one tenant against another tenant's notebook.
        other_team = Team.objects.create(organization=self.organization, name="other")
        stranger = Notebook.objects.create(team=other_team, short_id="nbdisp02")

        with self.assertRaises(ValueError), team_scope(self.team.id):
            dispatch_node_run(stranger, self.user, self.team, self._request())

        mock_enqueue.assert_not_called()
        self.assertFalse(NotebookNodeRun.objects.for_team(self.team.id).filter(notebook=stranger).exists())


class TestKernelIntrospection(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.notebook = Notebook.objects.create(team=self.team, short_id="nbintro1")

    def _create_runtime(self) -> KernelRuntime:
        return KernelRuntime.objects.create(
            team=self.team,
            notebook=self.notebook,
            notebook_short_id=self.notebook.short_id,
            user=self.user,
            status=KernelRuntime.Status.RUNNING,
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id="sbx-1",
            server_url="http://localhost:12345",
            server_connect_token="connect-tok",
        )

    def _post(self, route: str, **data):
        return self.client.post(
            f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/kernel/{route}/",
            {"code": "df.he", "cursor_pos": 5, **data},
            format="json",
        )

    @parameterized.expand([("denied", "none", 403), ("readable", "viewer", 200)])
    def test_kernel_execute_follows_what_the_kernel_read(self, _name, access_level, expected):
        set_tracing_access(self, access_level)
        runtime = self._create_runtime()
        runtime.read_scopes = ["tracing"]
        runtime.save(update_fields=["read_scopes"])
        service = KernelRuntimeService()
        handle = _KernelHandle(
            runtime=runtime,
            lock_name="lock",
            started_at=timezone.now(),
            last_activity_at=timezone.now(),
            backend=KernelRuntime.Backend.DOCKER,
            sandbox_id=runtime.sandbox_id,
        )
        # The sandbox is the boundary: everything above it, the view's check included, runs for real.
        with (
            patch(
                "products.notebooks.backend.presentation.views.notebook.get_kernel_runtime",
                return_value=service.get_kernel_runtime(self.notebook, self.user),
            ),
            patch.object(service, "_ensure_handle", return_value=handle),
            patch.object(service, "_acquire_lock", return_value=nullcontext()),
            patch.object(service, "_is_handle_alive", return_value=True),
            patch.object(service, "_execute_in_sandbox", return_value=MagicMock(as_dict=lambda: {})),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/kernel/execute/",
                {"code": "print(spans)"},
                format="json",
            )
        self.assertEqual(response.status_code, expected)

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_without_running_kernel_answers_empty_and_never_calls_a_sandbox(self, mock_post):
        response = self._post("complete")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"matches": [], "cursor_start": 5, "cursor_end": 5})
        self.assertEqual(self._post("inspect").json(), {"found": False, "text": ""})
        mock_post.assert_not_called()

    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_proxies_to_kernel_with_a_command_token_the_sandbox_accepts(self, mock_post):
        runtime = self._create_runtime()
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            "matches": [{"text": "df.head", "type": "function"}],
            "cursor_start": 0,
            "cursor_end": 5,
        }
        response = self._post("complete")
        self.assertEqual(response.json()["matches"], [{"text": "df.head", "type": "function"}])
        self.assertTrue(mock_post.call_args.args[0].endswith("/complete"))
        sent = mock_post.call_args.kwargs["json"]
        self.assertEqual((sent["code"], sent["cursor_pos"]), ("df.he", 5))
        self.assertTrue(
            kernel_auth.verify_command_token(
                kernel_server_secret(str(runtime.id)),
                sent["run_id"],
                mock_post.call_args.kwargs["headers"]["X-Command-Token"],
            )
        )

    @parameterized.expand([("readable", "viewer", 1), ("denied", "none", 0)])
    @patch("products.notebooks.backend.presentation.views.notebook.get_kernel_runtime")
    def test_kernel_status_lists_frames_only_to_readers_of_the_kernel_data(
        self, _name, access_level, expected_frames, mock_runtime
    ):
        sandbox_class = mock_runtime.return_value.service._get_sandbox_class.return_value
        sandbox_class.get_by_id.return_value.get_status.return_value = SandboxStatus.RUNNING
        set_tracing_access(self, access_level)
        runtime = self._create_runtime()
        runtime.read_scopes = ["tracing"]
        runtime.frames = [{"name": "spans", "kind": "dataframe", "columns": [], "row_count": 3}]
        runtime.save(update_fields=["read_scopes", "frames"])
        response = self.client.get(f"/api/projects/{self.team.id}/notebooks/{self.notebook.short_id}/kernel/status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["frames"]), expected_frames)

    @parameterized.expand([("route_missing", 404), ("kernel_error", 500)])
    @patch("products.notebooks.backend.sql_v2.requests.post")
    def test_kernel_that_cannot_answer_gives_no_matches(self, _name, status, mock_post):
        self._create_runtime()
        mock_post.return_value.status_code = status
        response = self._post("complete")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["matches"], [])
