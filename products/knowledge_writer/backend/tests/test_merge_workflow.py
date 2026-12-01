import os
import hmac
import json
import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, call, patch

from django.conf import settings
from django.core.cache import cache, caches
from django.test import RequestFactory, override_settings

import requests
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment, WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.ingress.dispatch.dedup import INGRESS_DEDUP_CACHE_ALIAS
from posthog.ingress.dispatch.dispatcher import WebhookDispatcher
from posthog.ingress.dispatch.loading import reset_consumer_registry
from posthog.ingress.dispatch.registry import ConsumerRegistry
from posthog.ingress.github.provider import SPECS, build_github_provider
from posthog.ingress.views import build_webhook_view
from posthog.models.integration import Integration
from posthog.redis import get_client
from posthog.token_bucket import Budget

from products.knowledge_writer.backend.adapters.repo_merge import pull_request_dedupe_id
from products.knowledge_writer.backend.facade import finished_check_hooks
from products.knowledge_writer.backend.facade.contracts import DocsCommandRequest, IntakeOutcome, IntakeStatus
from products.knowledge_writer.backend.facade.enums import DocsRequestSource, MergeCheckFailure
from products.knowledge_writer.backend.facade.finished_check_hooks import FinishedDocsCheck
from products.knowledge_writer.backend.temporal import pending_request_workflow
from products.knowledge_writer.backend.temporal.client import (
    docs_check_id,
    merge_check_workflow_id,
    start_command_check_workflow,
)
from products.knowledge_writer.backend.temporal.merge_workflow import (
    MergeCheckInputs,
    MergeCheckNotAdmitted,
    MergeCheckWorkflow,
    check_merge,
    merge_check_budget_key,
    tell_docs_check_waiters_activity,
)
from products.knowledge_writer.backend.temporal.pending_request_workflow import (
    PendingRequestInputs,
    PendingRequestWorkflow,
    launch_pending_request_activity,
    pending_request_workflow_id,
    poll_pending_request_activity,
    start_pending_request_workflow,
)
from products.knowledge_writer.backend.temporal.reconcile_workflow import (
    PULL_REQUESTS_PER_PAGE,
    reconcile_merged_pull_requests_activity,
    reconciled_at_cache_key,
)
from products.knowledge_writer.backend.webhook_consumers import WEBHOOK_CONSUMERS
from products.knowledge_writer.merge_check.check import no_docs_report
from products.knowledge_writer.merge_check.deadline import CheckDeadlineExceeded
from products.knowledge_writer.merge_check.sources import LandedChange

MERGE_COMMIT_SHA = "b" * 40
PULL_REQUEST_NUMBER = 7
LANDED = LandedChange(repository="PostHog/posthog", after=MERGE_COMMIT_SHA, pull_request_number=PULL_REQUEST_NUMBER)
WEBHOOK_SECRET = "test-knowledge-writer-webhook-secret"
LINKED_INSTALLATION_ID = 1234
START_MERGE_CHECK = "products.knowledge_writer.backend.temporal.client.start_merge_check"
KNOWLEDGE_WRITER_ENABLED = "products.knowledge_writer.backend.settings.is_writer_enabled"
RECONCILE_MODULE = "products.knowledge_writer.backend.temporal.reconcile_workflow"
MERGE_WORKFLOW_MODULE = "products.knowledge_writer.backend.temporal.merge_workflow"
PENDING_REQUEST_MODULE = "products.knowledge_writer.backend.temporal.pending_request_workflow"
TEMPORAL_CONNECT = "products.knowledge_writer.backend.temporal.client.async_connect"
SIGNAL_PULL_REQUEST_CLOSED = "products.knowledge_writer.backend.temporal.client.signal_pull_request_closed"
WRITER_BRANCH = "knowledge-writer/0123456789ab"


@pytest.fixture
def writer_env(team, user):
    Integration.objects.create(team=team, kind="github", integration_id=str(LINKED_INSTALLATION_ID), config={})
    with patch.dict(
        os.environ,
        {
            "KNOWLEDGE_WRITER_TEAM_ID": str(team.id),
            "KNOWLEDGE_WRITER_USER_ID": str(user.id),
            "KNOWLEDGE_WRITER_DOCS_REPOSITORY": "PostHog/posthog.com",
            "KNOWLEDGE_WRITER_SOURCE_REPOSITORIES": "PostHog/posthog, PostHog/posthog-js",
        },
    ):
        yield


@pytest.fixture
def github_webhook_view():
    reset_consumer_registry()
    caches[INGRESS_DEDUP_CACHE_ALIAS].clear()
    dispatcher = WebhookDispatcher(ConsumerRegistry(providers=SPECS, consumers=WEBHOOK_CONSUMERS))
    with (
        patch("posthog.ingress.views.get_dispatcher", return_value=dispatcher),
        override_settings(GITHUB_WEBHOOK_SECRET=WEBHOOK_SECRET),
    ):
        yield build_webhook_view(build_github_provider("posthog"))
    reset_consumer_registry()
    caches[INGRESS_DEDUP_CACHE_ALIAS].clear()


def _merged_pull_request_delivery(
    *,
    action: str = "closed",
    is_merged: bool = True,
    repository: str = "PostHog/posthog",
    is_private: bool = False,
    installation_id: int | None = LINKED_INSTALLATION_ID,
    head_branch: str = "feat/flag-banner",
) -> dict[str, object]:
    delivery: dict[str, object] = {
        "action": action,
        "pull_request": {
            "number": PULL_REQUEST_NUMBER,
            "title": "feat: add flag banner",
            "html_url": f"https://github.com/{repository}/pull/{PULL_REQUEST_NUMBER}",
            "merged": is_merged,
            "merged_at": "2026-11-09T12:00:00Z" if is_merged else None,
            "merge_commit_sha": MERGE_COMMIT_SHA,
            "base": {"ref": "stack/parent-branch"},
            "head": {"ref": head_branch, "repo": {"full_name": repository}},
        },
        "repository": {"full_name": repository, "default_branch": "master", "private": is_private},
    }
    if installation_id is not None:
        delivery["installation"] = {"id": installation_id}
    return delivery


def _post_signed(view, payload: dict[str, object], *, delivery_id: str = "delivery-1"):
    body = json.dumps(payload).encode("utf-8")
    request = RequestFactory().post(
        "/webhooks/github/",
        data=body,
        content_type="application/json",
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": delivery_id,
            "X-Hub-Signature-256": "sha256=" + hmac.digest(WEBHOOK_SECRET.encode(), body, "sha256").hex(),
        },
    )
    return view(request)


@pytest.mark.django_db
@pytest.mark.parametrize(
    "delivery, starts_merge_check, signals_writer_pull_request",
    [
        pytest.param(_merged_pull_request_delivery(), True, False, id="merged_into_a_stack_parent_branch"),
        pytest.param(_merged_pull_request_delivery(is_merged=False), False, False, id="closed_without_merging"),
        pytest.param(_merged_pull_request_delivery(action="synchronize"), False, False, id="not_closed"),
        pytest.param(_merged_pull_request_delivery(is_private=True), False, False, id="private_repository"),
        pytest.param(
            _merged_pull_request_delivery(repository="PostHog/posthog.com"), False, False, id="unlisted_repository"
        ),
        pytest.param(_merged_pull_request_delivery(installation_id=None), False, False, id="no_installation"),
        pytest.param(
            _merged_pull_request_delivery(repository="PostHog/posthog.com", head_branch=WRITER_BRANCH),
            False,
            True,
            id="writer_docs_pull_request_closed",
        ),
        pytest.param(
            _merged_pull_request_delivery(repository="PostHog/posthog.com", head_branch=WRITER_BRANCH, action="opened"),
            False,
            False,
            id="writer_docs_pull_request_opened",
        ),
        pytest.param(
            _merged_pull_request_delivery(head_branch=WRITER_BRANCH), True, False, id="writer_branch_in_a_source"
        ),
    ],
)
def test_a_signed_merged_pull_request_starts_the_merge_check(
    team, writer_env, github_webhook_view, delivery, starts_merge_check, signals_writer_pull_request
) -> None:
    with (
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=True) as is_writer_enabled,
        patch(START_MERGE_CHECK) as start_merge_check,
        patch(SIGNAL_PULL_REQUEST_CLOSED) as signal_pull_request_closed,
    ):
        response = _post_signed(github_webhook_view, delivery)

    assert response.status_code == 202
    is_writer_enabled.assert_not_called()
    assert signal_pull_request_closed.call_args_list == (
        [call("PostHog/posthog.com", PULL_REQUEST_NUMBER)] if signals_writer_pull_request else []
    )
    if not starts_merge_check:
        start_merge_check.assert_not_called()
        return
    start_merge_check.assert_called_once_with(LANDED, team_id=team.id, installation_id=str(LINKED_INSTALLATION_ID))


@pytest.mark.django_db
def test_a_redelivered_merged_pull_request_starts_one_merge_check(team, writer_env, github_webhook_view) -> None:
    with (
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=True),
        patch(START_MERGE_CHECK) as start_merge_check,
    ):
        for _ in range(2):
            assert _post_signed(github_webhook_view, _merged_pull_request_delivery()).status_code == 202

    start_merge_check.assert_called_once_with(LANDED, team_id=team.id, installation_id=str(LINKED_INSTALLATION_ID))


@pytest.mark.django_db
@pytest.mark.parametrize(
    "installation_id, pull_request_number, is_writer_enabled, reads_github, recorded_reasons, origin",
    [
        pytest.param(
            str(LINKED_INSTALLATION_ID),
            PULL_REQUEST_NUMBER,
            True,
            True,
            ("merge_check_failed", "no_docs_github"),
            DocsRequestSource.REPO_MERGE,
            id="linked_installation",
        ),
        pytest.param(
            "9999",
            PULL_REQUEST_NUMBER,
            True,
            False,
            ("not_admitted", None),
            DocsRequestSource.REPO_MERGE,
            id="installation_not_linked",
        ),
        pytest.param(
            str(LINKED_INSTALLATION_ID),
            PULL_REQUEST_NUMBER,
            False,
            False,
            ("not_admitted", None),
            DocsRequestSource.REPO_MERGE,
            id="writer_disabled",
        ),
        pytest.param(
            None,
            PULL_REQUEST_NUMBER,
            False,
            True,
            ("merge_check_failed", "no_docs_github"),
            DocsRequestSource.REPO_MERGE,
            id="started_by_the_reconcile",
        ),
        pytest.param(
            None,
            None,
            False,
            False,
            ("merge_check_failed", "no_pull_request_number"),
            DocsRequestSource.REPO_MERGE,
            id="started_without_a_pull_request_number",
        ),
        pytest.param(
            None,
            PULL_REQUEST_NUMBER,
            False,
            False,
            ("not_admitted", None),
            DocsRequestSource.COMMAND_TAG,
            id="docs_command_while_the_writer_is_disabled",
        ),
    ],
)
def test_a_merge_check_reads_github_only_for_a_numbered_pull_request_of_the_linked_writer(
    team, writer_env, installation_id, pull_request_number, is_writer_enabled, reads_github, recorded_reasons, origin
) -> None:
    inputs = MergeCheckInputs(
        commit_sha=MERGE_COMMIT_SHA,
        team_id=team.id,
        pull_request_number=pull_request_number,
        installation_id=installation_id,
        origin=origin,
    )
    with (
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=is_writer_enabled),
        patch(f"{MERGE_WORKFLOW_MODULE}.docs_github", return_value=None) as docs_github,
        patch(f"{MERGE_WORKFLOW_MODULE}.intake.submit") as submit,
    ):
        check_merge(inputs, is_final_attempt=True)

    assert docs_github.called == reads_github
    verdict = submit.call_args.args[0]
    assert (verdict.reason, verdict.failure_reason) == recorded_reasons


@pytest.mark.django_db
@pytest.mark.parametrize(
    "merged_at, checked_change, failure_reason",
    [
        pytest.param("2026-11-09T12:00:00Z", LANDED, None, id="merged"),
        pytest.param(None, None, MergeCheckFailure.PULL_REQUEST_NOT_MERGED, id="not_merged"),
    ],
)
def test_a_docs_command_check_judges_the_merge_its_pull_request_names_and_returns_how_it_ended(
    team, writer_env, merged_at, checked_change, failure_reason
) -> None:
    listed = {
        "number": PULL_REQUEST_NUMBER,
        "merge_commit_sha": MERGE_COMMIT_SHA,
        "merged_at": merged_at,
        "title": "Add a retention option",
        "html_url": f"https://github.com/PostHog/posthog/pull/{PULL_REQUEST_NUMBER}",
    }
    inputs = MergeCheckInputs(
        commit_sha=None,
        team_id=team.id,
        pull_request_number=PULL_REQUEST_NUMBER,
        origin=DocsRequestSource.COMMAND_TAG,
        requested_by="@octo",
    )
    with (
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=True),
        patch(f"{MERGE_WORKFLOW_MODULE}.docs_github", return_value=MagicMock()),
        patch(f"{MERGE_WORKFLOW_MODULE}.read_pull_request", return_value=listed),
        patch(f"{MERGE_WORKFLOW_MODULE}.judge_client", return_value=MagicMock()),
        patch(
            f"{MERGE_WORKFLOW_MODULE}.run_merge_check", return_value=no_docs_report(LANDED, title="", reason="judge")
        ) as run_merge_check,
        patch(f"{MERGE_WORKFLOW_MODULE}.intake.submit", return_value=IntakeOutcome(status="no_docs")) as submit,
    ):
        finished = check_merge(inputs, is_final_attempt=True)

    assert (run_merge_check.call_args.args[0] if run_merge_check.called else None) == checked_change
    verdict = submit.call_args.args[0]
    assert (verdict.source, verdict.subject_id, verdict.failure_reason) == (
        DocsRequestSource.COMMAND_TAG,
        pull_request_dedupe_id("PostHog/posthog", PULL_REQUEST_NUMBER),
        failure_reason,
    )
    assert finished == FinishedDocsCheck(
        status="no_docs", failure_reason=failure_reason, pull_request_url=None, reason=verdict.reason
    )


@pytest.mark.parametrize(
    "scripted_outcomes, expected_can_wait",
    [
        pytest.param(["waiting", "waiting", "waiting", "started"], [True, True, True, False], id="wait_runs_out"),
        pytest.param(["waiting", "capped", "started"], [True, True, True], id="cap_clears_while_waiting"),
        pytest.param(
            ["waiting", "waiting", "waiting", ConnectionError("GitHub blip"), "started"],
            [True, True, True, False, False],
            id="final_launch_retries_a_github_blip",
        ),
    ],
)
async def test_a_waiting_request_polls_until_it_launches(
    monkeypatch, scripted_outcomes: list[IntakeStatus | Exception], expected_can_wait: list[bool]
) -> None:
    monkeypatch.setattr(pending_request_workflow, "MAX_POLLS", 3)
    remaining_outcomes = iter(scripted_outcomes)
    polled_can_wait: list[bool] = []

    def launch_pending_request(serialized_request: str, *, team_id: int, can_wait: bool) -> IntakeOutcome:
        polled_can_wait.append(can_wait)
        outcome = next(remaining_outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return IntakeOutcome(status=outcome)

    monkeypatch.setattr(pending_request_workflow, "launch_pending_request", launch_pending_request)
    inputs = PendingRequestInputs(team_id=1, dedupe_id="repo_merge:PostHog/posthog#7", request_json="{}")
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            workflows=[PendingRequestWorkflow],
            activities=[poll_pending_request_activity, launch_pending_request_activity],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with patch(f"{PENDING_REQUEST_MODULE}.async_connect", new=AsyncMock(return_value=env.client)):
                for _redelivery in range(2):
                    await start_pending_request_workflow(inputs)
            await env.sleep(pending_request_workflow.POLL_INTERVAL * 4)
            await env.client.get_workflow_handle(pending_request_workflow_id(inputs.dedupe_id)).result()

    assert polled_can_wait == expected_can_wait


@pytest.mark.parametrize(
    "check_fails, failure_reason",
    [
        pytest.param(False, None, id="check_finished"),
        pytest.param(True, MergeCheckFailure.RETRIES_EXHAUSTED, id="check_failed"),
    ],
)
async def test_every_docs_command_that_joins_a_running_check_hears_how_it_ended(
    monkeypatch, check_fails, failure_reason
) -> None:
    told: list[FinishedDocsCheck] = []
    monkeypatch.setattr(
        finished_check_hooks,
        "_finished_docs_check_hooks",
        [MagicMock(side_effect=RuntimeError("a hook failure never fails the check")), told.append],
    )
    check_may_end = asyncio.Event()

    @activity.defn(name="run_merge_check_activity")
    async def run_merge_check_activity(inputs: MergeCheckInputs) -> FinishedDocsCheck:
        await check_may_end.wait()
        if check_fails:
            raise ApplicationError("GitHub is down", non_retryable=True)
        return FinishedDocsCheck(status="no_docs", failure_reason=None, pull_request_url=None)

    command = DocsCommandRequest(
        repository="PostHog/posthog",
        pull_request_number=PULL_REQUEST_NUMBER,
        note="",
        requested_by="@octo",
        requested_by_user_id=42,
    )
    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(
            env.client,
            task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
            workflows=[MergeCheckWorkflow],
            activities=[run_merge_check_activity, tell_docs_check_waiters_activity],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with patch(TEMPORAL_CONNECT, new=AsyncMock(return_value=env.client)):
                for waiter_id in ("first-waiter", "joining-waiter"):
                    await start_command_check_workflow(command, team_id=1, waiter_id=waiter_id)
            check_may_end.set()
            handle = env.client.get_workflow_handle(docs_check_id("PostHog/posthog", PULL_REQUEST_NUMBER))
            if check_fails:
                with pytest.raises(WorkflowFailureError):
                    await handle.result()
            if not check_fails:
                await handle.result()

    assert sorted(waiter_id for finished in told for waiter_id in finished.waiter_ids) == [
        "first-waiter",
        "joining-waiter",
    ]
    assert {finished.failure_reason for finished in told} == {failure_reason}


@pytest.mark.django_db
def test_a_team_past_its_check_budget_records_capped_merges_without_reading_github(team, writer_env) -> None:
    inputs = MergeCheckInputs(commit_sha=MERGE_COMMIT_SHA, team_id=team.id, pull_request_number=PULL_REQUEST_NUMBER)
    get_client().delete(merge_check_budget_key(team.id))
    with (
        patch(f"{MERGE_WORKFLOW_MODULE}.MERGE_CHECK_BUDGET", Budget(burst=1, per_hour=1)),
        patch(f"{MERGE_WORKFLOW_MODULE}.docs_github", side_effect=[MagicMock(), None]) as docs_github,
        patch(f"{MERGE_WORKFLOW_MODULE}.judge_client", return_value=MagicMock()),
        patch(f"{MERGE_WORKFLOW_MODULE}.run_merge_check", side_effect=CheckDeadlineExceeded()),
        patch(f"{MERGE_WORKFLOW_MODULE}.intake.submit") as submit,
    ):
        with pytest.raises(CheckDeadlineExceeded):
            check_merge(inputs, is_final_attempt=False)
        check_merge(inputs, is_final_attempt=True)
        check_merge(inputs, is_final_attempt=True)

    assert docs_github.call_count == 2
    assert [(call.args[0].reason, call.args[0].failure_reason) for call in submit.call_args_list] == [
        ("merge_check_failed", MergeCheckFailure.NO_DOCS_GITHUB),
        ("check_capped", MergeCheckFailure.CHECK_CAPPED),
    ]


@pytest.mark.django_db
def test_a_refused_delivery_is_retried_before_its_final_attempt(team, writer_env) -> None:
    inputs = MergeCheckInputs(commit_sha=MERGE_COMMIT_SHA, team_id=team.id, installation_id=str(LINKED_INSTALLATION_ID))
    with patch(KNOWLEDGE_WRITER_ENABLED, return_value=False), pytest.raises(MergeCheckNotAdmitted):
        check_merge(inputs, is_final_attempt=False)


@pytest.mark.django_db
def test_the_merge_pushes_endpoint_is_gone(client, team, user, writer_env) -> None:
    client.force_login(user)

    response = client.post(
        f"/api/projects/{team.id}/knowledge_writer/merge_pushes/",
        {"commit_sha": MERGE_COMMIT_SHA},
        content_type="application/json",
    )

    assert response.status_code == 404


class ClosedPullRequests:
    def __init__(self, pull_request_pages_by_repository: dict[str, list[list[dict[str, Any]]]]) -> None:
        self.pull_request_pages_by_repository = pull_request_pages_by_repository
        self.requested_pages: list[tuple[str, int]] = []

    def api_request(self, method, path, *, endpoint, params=None, headers=None, priority=None):
        response = MagicMock()
        repository = path.removeprefix("/repos/").removesuffix("/pulls")
        if repository not in self.pull_request_pages_by_repository and not repository.endswith("-js"):
            response.raise_for_status.side_effect = requests.HTTPError("404 Not Found", response=response)
            return response
        if not path.endswith("/pulls"):
            response.json.return_value = {"default_branch": "main", "private": repository.endswith("-js")}
            return response
        assert (params["state"], params["sort"], params["direction"]) == ("closed", "updated", "desc")
        page = int(params["page"])
        self.requested_pages.append((repository, page))
        response.json.return_value = self.pull_request_pages_by_repository[repository][page - 1]
        return response


RECONCILE_STARTED_AT = datetime(2026, 11, 9, 18, 0, tzinfo=UTC)


def _closed_pull_request(number: int, *, merged_hours_ago: float | None, updated_hours_ago: float) -> dict[str, Any]:
    merged_at = None if merged_hours_ago is None else RECONCILE_STARTED_AT - timedelta(hours=merged_hours_ago)
    return {
        "number": number,
        "title": "feat: add flag banner",
        "html_url": f"https://github.com/PostHog/posthog/pull/{number}",
        "merged_at": merged_at and merged_at.isoformat().replace("+00:00", "Z"),
        "updated_at": (RECONCILE_STARTED_AT - timedelta(hours=updated_hours_ago)).isoformat().replace("+00:00", "Z"),
        "merge_commit_sha": f"{number:040d}",
    }


@pytest.mark.parametrize(
    "hours_since_last_reconcile, checked_pull_request_numbers",
    [
        pytest.param(None, [1, 3], id="nothing saved looks back three hours"),
        pytest.param(6, [1, 3, 4], id="an outage looks back to the last reconcile"),
    ],
)
@pytest.mark.django_db(transaction=True)
async def test_the_hourly_reconcile_starts_a_numbered_check_for_each_pull_request_merged_since_the_last_reconcile(
    team, writer_env, hours_since_last_reconcile, checked_pull_request_numbers
) -> None:
    cache.delete(reconciled_at_cache_key("PostHog/posthog"))
    if hours_since_last_reconcile is not None:
        last_reconciled_at = RECONCILE_STARTED_AT - timedelta(hours=hours_since_last_reconcile)
        cache.set(reconciled_at_cache_key("PostHog/posthog"), last_reconciled_at)
    recently_updated = [
        _closed_pull_request(1, merged_hours_ago=1, updated_hours_ago=0.5),
        _closed_pull_request(2, merged_hours_ago=None, updated_hours_ago=1),
        _closed_pull_request(3, merged_hours_ago=2, updated_hours_ago=2),
        _closed_pull_request(4, merged_hours_ago=8, updated_hours_ago=2),
        _closed_pull_request(5, merged_hours_ago=72, updated_hours_ago=2),
    ]
    filler = [_closed_pull_request(6, merged_hours_ago=None, updated_hours_ago=2)] * (PULL_REQUESTS_PER_PAGE - 5)
    older_page = [_closed_pull_request(7, merged_hours_ago=10, updated_hours_ago=10)]
    github = ClosedPullRequests({"PostHog/posthog": [[*recently_updated, *filler], older_page]})
    temporal = MagicMock(start_workflow=AsyncMock())

    with (
        patch.dict(
            os.environ, {"KNOWLEDGE_WRITER_SOURCE_REPOSITORIES": "PostHog/renamed, PostHog/posthog, PostHog/posthog-js"}
        ),
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=True),
        patch(f"{RECONCILE_MODULE}.docs_github", return_value=github),
        patch(f"{RECONCILE_MODULE}.async_connect", AsyncMock(return_value=temporal)) as async_connect,
        time_machine.travel(RECONCILE_STARTED_AT, tick=False),
    ):
        await ActivityEnvironment().run(reconcile_merged_pull_requests_activity)
        # The entry expires a day after the frozen time, so read it before the clock returns to now.
        reconciled_at = cache.get(reconciled_at_cache_key("PostHog/posthog"))

    assert github.requested_pages == [("PostHog/posthog", 1), ("PostHog/posthog", 2)]
    async_connect.assert_awaited_once()
    started = [
        (call.kwargs["id"], call.args[1].repository, call.args[1].pull_request_number)
        for call in temporal.start_workflow.await_args_list
    ]
    assert started == [
        (merge_check_workflow_id(f"{number:040d}"), "PostHog/posthog", number)
        for number in checked_pull_request_numbers
    ]
    assert reconciled_at == RECONCILE_STARTED_AT
