import os
import hmac
import json
import time
import base64

import pytest
from unittest.mock import MagicMock, patch

from django.core.cache import caches
from django.test import Client, override_settings

from posthog.ingress.dispatch.dedup import INGRESS_DEDUP_CACHE_ALIAS
from posthog.ingress.dispatch.loading import reset_consumer_registry
from posthog.models.integration import Integration

from products.knowledge_writer.backend.facade.contracts import DocsReport
from products.knowledge_writer.backend.logic import report_check
from products.knowledge_writer.backend.logic.report_check import ReportVerdict, check_docs_report

SIGNING_KEY = b"docs-report-signing-key"
DOCS_REPORTS_PATH = "/webhooks/knowledge_writer/docs-reports"
START_CHECK = "products.knowledge_writer.backend.temporal.client.start_docs_report_check"
PAGE_URL = "https://posthog.com/docs/session-replay/retention"
PAGE_TEXT = "Recordings are kept for 30 days by default.\n"
QUOTE = "Recordings are kept for 30 days by default."
REPORT = DocsReport(page_url=PAGE_URL, comment="Retention is 90 days now.")
KNOWLEDGE_WRITER_ENABLED = "products.knowledge_writer.backend.settings.is_writer_enabled"
PAGE_SOURCE_PATH = "contents/docs/session-replay/retention.mdx"


def _docs_github(page_text: str) -> MagicMock:
    def api_request(method: str, path: str, *, endpoint: str, **kwargs: object) -> MagicMock:
        if endpoint.endswith("/git/trees/{tree_sha}"):
            tree = {"tree": [{"path": PAGE_SOURCE_PATH, "type": "blob"}]}
            return MagicMock(status_code=200, json=MagicMock(return_value=tree))
        assert path.endswith(PAGE_SOURCE_PATH)
        return MagicMock(status_code=200, text=page_text)

    return MagicMock(api_request=api_request)


@pytest.fixture
def writer_env(team, user):
    with patch.dict(
        os.environ,
        {
            "KNOWLEDGE_WRITER_TEAM_ID": str(team.id),
            "KNOWLEDGE_WRITER_USER_ID": str(user.id),
            "KNOWLEDGE_WRITER_DOCS_REPOSITORY": "PostHog/posthog.com",
        },
    ):
        yield


def _post_report(payload: dict[str, object], *, signing_key: bytes) -> int:
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()))
    signature = base64.b64encode(
        hmac.digest(signing_key, f"delivery-1.{timestamp}.".encode() + body, "sha256")
    ).decode()
    with override_settings(DOCS_REPORT_WEBHOOK_SECRET=base64.b64encode(SIGNING_KEY).decode()):
        return (
            Client()
            .post(
                DOCS_REPORTS_PATH,
                data=body,
                content_type="application/json",
                headers={
                    "webhook-id": "delivery-1",
                    "webhook-timestamp": timestamp,
                    "webhook-signature": f"v1,{signature}",
                },
            )
            .status_code
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "page_url, signing_key, expected_status, starts_check",
    [
        (PAGE_URL, SIGNING_KEY, 202, True),
        (PAGE_URL, b"another-key", 403, False),
        ("https://example.com/docs/retention", SIGNING_KEY, 202, False),
    ],
    ids=["signed", "wrong_key", "page_outside_the_docs"],
)
def test_only_a_correctly_signed_report_of_a_docs_page_starts_a_check(
    team, writer_env, page_url, signing_key, expected_status, starts_check
) -> None:
    reset_consumer_registry()
    caches[INGRESS_DEDUP_CACHE_ALIAS].clear()
    payload = {"type": "docs_report", "page_url": page_url, "comment": REPORT.comment}
    with patch(START_CHECK) as start_check:
        assert _post_report(payload, signing_key=signing_key) == expected_status
    assert start_check.called is starts_check


@pytest.mark.django_db
@pytest.mark.parametrize(
    "is_actionable, quoted_sentence, expected_status",
    [(True, QUOTE, "started"), (True, "Recordings are kept for a year.", "no_docs"), (False, QUOTE, "no_docs")],
    ids=["quotes_the_page", "quote_not_on_the_page", "not_actionable"],
)
def test_a_report_starts_a_run_only_when_the_judge_quotes_the_page(
    team, user, writer_env, is_actionable, quoted_sentence, expected_status
) -> None:
    Integration.objects.create(
        team=team, kind="github", integration_id="31337", config={"account": {"name": "PostHog"}}
    )
    verdict = ReportVerdict(is_actionable=is_actionable, quoted_sentence=quoted_sentence, reason="reason")
    with (
        patch(KNOWLEDGE_WRITER_ENABLED, return_value=True),
        patch.object(report_check, "docs_reports_flag_state", return_value=True),
        patch.object(report_check, "docs_github", return_value=_docs_github(PAGE_TEXT)),
        patch.object(report_check, "judge_report", return_value=verdict),
        patch(
            "products.knowledge_writer.backend.logic.intake.launch_request",
            return_value=MagicMock(status="started", task_id=None),
        ) as launch,
    ):
        outcome = check_docs_report(REPORT, team_id=team.id, check_id="check-1")
    assert outcome.status == expected_status
    assert launch.called is (expected_status == "started")
