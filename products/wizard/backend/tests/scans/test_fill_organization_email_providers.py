import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import connection
from django.utils import timezone

import posthoganalytics

from posthog.models import Organization, Team
from posthog.test.waiting import wait_until

from products.wizard.backend.facade import api as wizard_facade
from products.wizard.backend.facade.contracts import RecordWizardScanInput, WizardScanSignal, WizardScanTool
from products.wizard.backend.models import WizardDetectedTool

COMMAND = "fill_organization_email_providers"


class FakeClient:
    sent: dict[str, list[str]] = {}
    failing_from: int | None = None
    stalling_from: int | None = None

    def __init__(self, *args: Any, on_error: Callable[[Exception, list], None], **kwargs: Any) -> None:
        self.on_error = on_error
        self.queued: dict[str, list[str]] = {}

    def group_identify(self, group_type: str, group_key: str, properties: dict[str, Any]) -> str:
        assert group_type == "organization"
        self.queued[group_key] = properties["email_providers"]
        return "event-uuid"

    @property
    def queue(self) -> SimpleNamespace:
        return SimpleNamespace(unfinished_tasks=len(self.queued))

    def flush(self, timeout_seconds: float | None) -> None:
        assert timeout_seconds is not None
        if self.stalling_from is not None and len(self.sent) >= self.stalling_from:
            return
        if self.failing_from is not None and len(self.sent) >= self.failing_from:
            self.on_error(Exception("capture is down"), [])
            self.queued = {}
            return
        self.sent.update(self.queued)
        self.queued = {}

    def shutdown(self) -> None:
        pass


@pytest.fixture
def organizations() -> dict[str, list[str]]:
    now = timezone.now()
    expected = {}
    for index, kinds in enumerate([["Resend", "SendGrid"], ["Postmark"], ["Loops"], ["Stripe"]]):
        organization = Organization.objects.create(name=f"organization {index}")
        for kind in kinds:
            team = Team.objects.create_with_data(initiating_user=None, organization=organization)
            WizardDetectedTool.objects.for_team(team.id).create(
                team=team, workspace_fingerprint="w", kind=kind, first_seen_at=now, last_seen_at=now, removed_at=now
            )
        if kinds != ["Stripe"]:
            expected[str(organization.id)] = kinds
    return expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    "arguments, sent, failing_from, stalling_from, error",
    [
        ([], 0, None, None, None),
        (["--apply"], 3, None, None, None),
        (["--apply", "--limit", "2"], 2, None, None, None),
        (["--apply"], 1, 1, None, "capture is down"),
        (["--apply"], 1, None, 1, "timed out"),
    ],
    ids=["dry_run", "apply", "limit", "failed_send", "stalled_send"],
)
def test_sends_the_stored_email_providers_of_each_organization(
    organizations: dict[str, list[str]],
    arguments: list[str],
    sent: int,
    failing_from: int | None,
    stalling_from: int | None,
    error: str | None,
) -> None:
    with (
        patch.object(posthoganalytics, "Client", FakeClient),
        patch.object(posthoganalytics, "disabled", False),
        patch.object(FakeClient, "sent", {}),
        patch.object(FakeClient, "failing_from", failing_from),
        patch.object(FakeClient, "stalling_from", stalling_from),
        patch("products.wizard.backend.logic.scans.ORGANIZATION_ID_BATCH_SIZE", 1),
    ):
        if error:
            with pytest.raises(CommandError, match=error):
                call_command(COMMAND, *arguments)
        else:
            call_command(COMMAND, *arguments)

        # Organizations are sent in id order.
        assert FakeClient.sent == {key: organizations[key] for key in sorted(organizations)[:sent]}


@pytest.mark.django_db(transaction=True)
def test_a_scan_during_the_send_publishes_its_newer_list_after_the_fill(organizations: dict[str, list[str]]) -> None:
    organization_id = sorted(organizations)[0]
    team = Team.objects.filter(organization_id=organization_id).first()
    assert team is not None
    arrived: list[tuple[str, list[str]]] = []
    group_identify = FakeClient.group_identify
    flush = FakeClient.flush

    def scan() -> None:
        try:
            _record_scan(team, "Mailgun")
        finally:
            connection.close()

    scan_thread = threading.Thread(target=scan)

    def group_identify_then_scan(
        client: FakeClient, group_type: str, group_key: str, properties: dict[str, Any]
    ) -> str:
        event = group_identify(client, group_type, group_key, properties)
        if group_key == organization_id and scan_thread.ident is None:
            scan_thread.start()
            wait_until(lambda: not scan_thread.is_alive() or _waiting_on_an_advisory_lock())
        return event

    def flush_and_record(client: FakeClient, timeout_seconds: float | None) -> None:
        arrived.extend(client.queued.items())
        flush(client, timeout_seconds)

    with (
        patch.object(posthoganalytics, "Client", FakeClient),
        patch.object(posthoganalytics, "disabled", False),
        patch.object(FakeClient, "sent", {}),
        patch.object(FakeClient, "failing_from", None),
        patch.object(FakeClient, "group_identify", group_identify_then_scan),
        patch.object(FakeClient, "flush", flush_and_record),
        patch("posthoganalytics.capture"),
        patch(
            "posthoganalytics.group_identify",
            side_effect=lambda _type, key, properties: arrived.append((key, properties["email_providers"])),
        ),
    ):
        call_command(COMMAND, "--apply")
        scan_thread.join()

    assert [providers for key, providers in arrived if key == organization_id] == [
        organizations[organization_id],
        sorted([*organizations[organization_id], "Mailgun"]),
    ]


@pytest.mark.django_db(transaction=True)
def test_a_scan_sends_without_the_lock_when_a_stuck_fill_holds_it(organizations: dict[str, list[str]]) -> None:
    organization_id = sorted(organizations)[0]
    team = Team.objects.filter(organization_id=organization_id).first()
    assert team is not None
    locked, release = threading.Event(), threading.Event()

    def stuck_fill() -> None:
        try:
            with wizard_facade.organization_email_providers_lock([organization_id]):
                locked.set()
                release.wait()
        finally:
            connection.close()

    fill_thread = threading.Thread(target=stuck_fill)
    fill_thread.start()
    try:
        locked.wait()
        with (
            patch("products.wizard.backend.logic.scans.SCAN_LOCK_WAIT_SECONDS", 0.1),
            patch("posthoganalytics.capture"),
            patch("posthoganalytics.group_identify") as group_identify,
        ):
            _record_scan(team, "Mailgun")
    finally:
        release.set()
        fill_thread.join()

    assert group_identify.call_args.kwargs["properties"]["email_providers"] == sorted(
        [*organizations[organization_id], "Mailgun"]
    )


def _record_scan(team: Team, kind: str) -> None:
    wizard_facade.record_scan(
        RecordWizardScanInput(
            team_id=team.id,
            created_by_id=None,
            session_id="concurrent",
            program="posthog-integration",
            wizard_version="2.0.0",
            workspace_fingerprint="w",
            scanned_at=timezone.now(),
            tools=(WizardScanTool(kind=kind, signals=(WizardScanSignal(source="npm", name=kind.lower(), file=None),)),),
        )
    )


def _waiting_on_an_advisory_lock() -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
        return cursor.fetchone()[0] > 0
