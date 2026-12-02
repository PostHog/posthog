from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.utils import timezone

from parameterized import parameterized

from posthog.models import Team
from posthog.models.scoping import team_scope

from products.alerts_platform.backend.delivery.dispatch import add_late_image, deliver
from products.alerts_platform.backend.delivery.thread_store import (
    DELIVERED_KEYS_CAP,
    EXPIRED_THREAD_RETRY_GRACE,
    PENDING_CLAIM_TTL,
    DatabaseThreadStore,
    Opening,
    ThreadBusy,
    ThreadKey,
    prune_expired_threads,
)
from products.alerts_platform.backend.delivery.transport import MessageHandle
from products.alerts_platform.backend.facade.contracts import LateImageResult, MessageImage, SourceKind
from products.alerts_platform.backend.models import PlatformAlertConfiguration, PlatformAlertThread
from products.alerts_platform.backend.tests.test_delivery_dispatch import TARGET, FakeTransport, _announcement

FIRING = datetime(2026, 9, 30, 9, tzinfo=UTC)
THREAD_TTL = timedelta(days=30)
ROOT = MessageHandle(external_ref={"channel": "C-ENG", "ts": "1"})


class TestDatabaseThreadStore(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        with team_scope(self.team.id):
            self.configuration = PlatformAlertConfiguration.objects.create(
                team=self.team,
                name="API errors",
                source_kind=PlatformAlertConfiguration.SourceKind.LOGS,
                source_config={},
                check_interval_minutes=10,
            )
        self.store = DatabaseThreadStore(self.team.id)

    def _key(self, grouping_key: str = "", episode: datetime | None = FIRING) -> ThreadKey:
        return ThreadKey(
            configuration_id=str(self.configuration.id),
            grouping_key=grouping_key,
            provider="slack",
            channel_target="C-ENG",
            episode_started_at=episode,
        )

    def test_an_evaluation_that_already_landed_is_not_sent_again(self) -> None:
        key = self._key()
        with time_machine.travel(FIRING, tick=False):
            claim = self.store.claim(key, "eval-1")
        assert claim is not None
        with time_machine.travel(FIRING + timedelta(minutes=10), tick=False):
            self.store.delivered(claim, MessageHandle(external_ref={"channel": "C-ENG", "ts": "1"}))

        with team_scope(self.team.id):
            assert PlatformAlertThread.objects.get(id=claim.thread_id).updated_at == FIRING + timedelta(minutes=10)

        assert self.store.claim(key, "eval-1") is None

    def test_a_later_evaluation_replies_to_the_message_that_opened_the_thread(self) -> None:
        root = MessageHandle(
            external_ref={"channel": "C-ENG", "ts": "1"},
            root_content={"blocks": [{"type": "header"}], "text": "API errors is firing"},
        )
        key = self._key()
        opener = self.store.claim(key, "eval-1")
        assert opener is not None
        self.store.delivered(opener, root)

        resolve = self.store.claim(key, "eval-2")
        assert resolve is not None
        assert resolve.handle == root

        # A reply's own handle must not replace the root's, or the next message would reply to
        # a reply and the conversation would walk away from where it started.
        self.store.delivered(resolve, MessageHandle(external_ref={"channel": "C-ENG", "ts": "2"}))
        third = self.store.claim(key, "eval-3")
        assert third is not None
        assert third.handle == root

    def test_the_first_confirmed_send_opens_the_thread_after_a_lost_answer(self) -> None:
        key = self._key()
        lost = self.store.claim(key, "eval-1")
        assert lost is not None
        self.store.delivered(lost, None)
        opener = self.store.claim(key, "eval-2")
        assert opener is not None
        self.store.delivered(opener, MessageHandle(external_ref={"channel": "C-ENG", "ts": "1"}))

        assert self.store.opening(key, "eval-2") == Opening.ROOT
        assert self.store.opening(key, "eval-1") == Opening.REPLY
        assert self.store.claim(key, "eval-1") is None

    @parameterized.expand([("fresh", timedelta(seconds=1), True), ("stale", PENDING_CLAIM_TTL * 2, False)])
    def test_a_claim_blocks_another_send_until_it_goes_stale(
        self, _name: str, age: timedelta, expect_busy: bool
    ) -> None:
        key = self._key()
        first = self.store.claim(key, "eval-1")
        assert first is not None
        with team_scope(self.team.id):
            PlatformAlertThread.objects.filter(id=first.thread_id).update(pending_claimed_at=timezone.now() - age)

        if expect_busy:
            with pytest.raises(ThreadBusy):
                self.store.claim(key, "eval-2")
        else:
            assert self.store.claim(key, "eval-2") is not None

    def test_a_send_that_a_dead_attempt_left_claimed_goes_out_once_the_claim_is_stale(self) -> None:
        transport = FakeTransport()

        def send() -> None:
            with patch("products.alerts_platform.backend.delivery.dispatch.record_delivery"):
                deliver(
                    transport=transport,
                    thread_store=self.store,
                    team_id=self.team.id,
                    configuration_id=str(self.configuration.id),
                    evaluation_key="eval-1",
                    target=TARGET,
                    destination_id="destination-1",
                    announcement=_announcement(episode_started_at=FIRING),
                )

        dead = self.store.claim(replace(self._key(), provider=transport.provider), "eval-1")
        assert dead is not None

        with pytest.raises(ThreadBusy):
            send()
        assert transport.sends == []

        with team_scope(self.team.id):
            PlatformAlertThread.objects.filter(id=dead.thread_id).update(
                pending_claimed_at=timezone.now() - PENDING_CLAIM_TTL * 2
            )
        send()
        send()

        assert len(transport.sends) == 1

    def test_a_superseded_holder_does_not_clear_the_claim_that_replaced_it(self) -> None:
        key = self._key()
        stalled = self.store.claim(key, "eval-1")
        assert stalled is not None
        with team_scope(self.team.id):
            PlatformAlertThread.objects.filter(id=stalled.thread_id).update(
                pending_claimed_at=timezone.now() - PENDING_CLAIM_TTL * 2
            )
        successor = self.store.claim(key, "eval-2")
        assert successor is not None

        self.store.release(stalled)

        with team_scope(self.team.id):
            thread = PlatformAlertThread.objects.get(id=successor.thread_id)
        assert thread.pending_evaluation_key == "eval-2"

    @parameterized.expand([("grouping_key", "search"), ("channel_target", "C-OTHER"), ("provider", "webhook")])
    def test_distinct_group_targets_do_not_share_handles_or_deduplication(self, field: str, value: str) -> None:
        key = self._key(grouping_key="checkout", episode=None)
        self._open_thread(key)

        other = self.store.claim(replace(key, **cast(dict[str, Any], {field: value})), "root")

        assert other is not None and other.handle is None

    def test_a_different_team_cannot_read_or_complete_a_thread_claim(self) -> None:
        other_team = Team.objects.create(organization=self.organization, name="Other")
        key = self._key(episode=None)
        claim = self.store.claim(key, "root")
        assert claim is not None

        other_store = DatabaseThreadStore(other_team.id)
        other_store.delivered(claim, ROOT)
        with pytest.raises(ThreadBusy):
            self.store.claim(key, "next")
        self.store.delivered(claim, ROOT)

        assert self.store.opening(key, "root") == Opening.ROOT
        assert other_store.opening(key, "root") == Opening.WAITING

    def _open_thread(self, key: ThreadKey) -> None:
        claim = self.store.claim(key, "root")
        assert claim is not None and claim.handle is None
        self.store.delivered(claim, ROOT)

    def test_the_expiry_clock_starts_at_success_and_a_retry_does_not_rotate_the_root(self) -> None:
        key = self._key(episode=None)
        with time_machine.travel(FIRING, tick=False) as clock:
            self._open_thread(key)
            clock.shift(THREAD_TTL - timedelta(days=1))
            reply = self.store.claim(key, "reply")
            assert reply is not None and reply.handle == ROOT
            clock.shift(timedelta(seconds=1))
            self.store.delivered(reply, None)

            clock.shift(THREAD_TTL - timedelta(seconds=1))
            before_expiry = self.store.claim(key, "probe")
            assert before_expiry is not None and before_expiry.handle == ROOT
            self.store.release(before_expiry)

            clock.shift(timedelta(seconds=1))
            assert self.store.claim(key, "reply") is None
            fresh = self.store.claim(key, "after-expiry")
            assert fresh is not None and fresh.handle is None
            self.store.delivered(fresh, None)
            assert self.store.claim(key, "reply") is None
            next_claim = self.store.claim(key, "next")
            assert next_claim is not None and next_claim.handle is None

    @parameterized.expand([("release",), ("image_edit",), ("ambiguous",)])
    def test_only_confirmed_notifications_extend_thread_life(self, outcome: str) -> None:
        key = self._key(episode=None)
        with time_machine.travel(FIRING, tick=False) as clock:
            self._open_thread(key)
            clock.shift(THREAD_TTL - timedelta(days=1))
            attempt = (
                self.store.claim_root_edit(key, "attempt", root_evaluation_key="root")
                if outcome == "image_edit"
                else self.store.claim(key, "attempt")
            )
            assert attempt is not None and attempt.handle == ROOT
            if outcome == "ambiguous":
                self.store.delivered(attempt, None, confirmed=False)
            else:
                self.store.release(attempt, root_content={"text": "Edited"} if outcome == "image_edit" else None)

            clock.shift(timedelta(days=1))
            assert self.store.opening(key, "root") == Opening.REPLY
            if outcome == "ambiguous":
                assert self.store.claim(key, "attempt") is None
            next_claim = self.store.claim(key, "next")
            assert next_claim is not None and next_claim.handle is None

    def test_a_live_claim_survives_expiry_and_a_stale_holder_cannot_overwrite_its_successor(self) -> None:
        key = self._key(episode=None)
        with time_machine.travel(FIRING, tick=False) as clock:
            self._open_thread(key)
            clock.shift(THREAD_TTL - timedelta(seconds=1))
            stalled = self.store.claim(key, "stalled")
            assert stalled is not None and stalled.handle == ROOT

            clock.shift(timedelta(seconds=1))
            with pytest.raises(ThreadBusy):
                self.store.claim(key, "successor")

            clock.shift(PENDING_CLAIM_TTL)
            successor = self.store.claim(key, "successor")
            assert successor is not None and successor.handle is None
            self.store.delivered(stalled, None)
            assert self.store.opening(key, "stalled") == Opening.WAITING
            with pytest.raises(ThreadBusy):
                self.store.claim(key, "contender")

    def test_the_root_keeps_its_identity_after_retry_history_eviction_but_not_after_rotation(self) -> None:
        key = self._key(episode=None)
        with time_machine.travel(FIRING, tick=False) as clock:
            self._open_thread(key)
            for i in range(DELIVERED_KEYS_CAP + 1):
                reply = self.store.claim(key, f"reply-{i}")
                assert reply is not None
                self.store.delivered(reply, None)

            assert self.store.opening(key, "reply-0") == Opening.WAITING
            assert self.store.opening(key, "reply-1") == Opening.REPLY
            assert self.store.opening(key, "root") == Opening.ROOT
            assert self.store.claim(key, "root") is None

            clock.shift(THREAD_TTL)
            replacement = self.store.claim(key, "replacement")
            assert replacement is not None and replacement.handle is None
            self.store.delivered(replacement, MessageHandle(external_ref={"channel": "C-ENG", "ts": "2"}))
            assert self.store.claim_root_edit(key, "late-image:root", root_evaluation_key="root") is None
            assert self.store.opening(key, "replacement") == Opening.ROOT

    def test_pruning_removes_only_bounded_idle_rows_after_the_retry_grace(self) -> None:
        episode = self._key(grouping_key="episode")
        expired = self._key(grouping_key="expired", episode=None)
        live = replace(expired, grouping_key="live")
        abandoned = replace(expired, grouping_key="abandoned")
        with time_machine.travel(FIRING, tick=False) as clock:
            for key in (episode, expired, live):
                self._open_thread(key)
            clock.shift(THREAD_TTL)
            lost_claim = self.store.claim(abandoned, "lost")
            assert lost_claim is not None
            assert prune_expired_threads() == 0

            clock.shift(EXPIRED_THREAD_RETRY_GRACE)
            live_claim = self.store.claim(live, "in-flight")
            assert live_claim is not None
            assert prune_expired_threads(limit=1) == 1
            assert prune_expired_threads(limit=1) == 1
            assert prune_expired_threads() == 0

            assert self.store.opening(expired, "root") == Opening.WAITING
            assert self.store.opening(episode, "root") == Opening.ROOT
            with pytest.raises(ThreadBusy):
                self.store.claim(live, "contender")
            new_claim = self.store.claim(abandoned, "new")
            assert new_claim is not None and new_claim.thread_id != lost_claim.thread_id

    def test_a_recent_ambiguous_send_protects_its_deduplication_marker_from_pruning(self) -> None:
        key = self._key(episode=None)
        with time_machine.travel(FIRING, tick=False) as clock:
            self._open_thread(key)
            clock.shift(THREAD_TTL + EXPIRED_THREAD_RETRY_GRACE)
            attempt = self.store.claim(key, "attempt")
            assert attempt is not None and attempt.handle is None
            self.store.delivered(attempt, None, confirmed=False)

            assert prune_expired_threads() == 0
            assert self.store.claim(key, "attempt") is None

    def test_a_late_image_edits_only_the_message_its_evaluation_opened_and_only_once(self) -> None:
        class ImageTransport(FakeTransport):
            provider = "slack"

            def __init__(self) -> None:
                super().__init__(handle=MessageHandle(external_ref={"ts": "1"}, root_content={"text": "Fired"}))
                self.images: list[MessageHandle] = []

            def add_root_image(self, *, root: MessageHandle, **_: Any) -> dict[str, Any]:
                if "image" in (root.root_content or {}):
                    return root.root_content or {}
                self.images.append(root)
                return {**(root.root_content or {}), "image": "chart"}

        transport = ImageTransport()
        image = MessageImage(url="https://example.com/chart.png", alt_text="Chart")
        firing = _announcement().transitions

        def late(evaluation_key: str) -> LateImageResult:
            return add_late_image(
                transport=transport,
                thread_store=self.store,
                team_id=self.team.id,
                configuration_id=str(self.configuration.id),
                evaluation_key=evaluation_key,
                target=TARGET,
                transitions=firing,
                image=image,
                source=SourceKind.LOGS,
            )

        def send(evaluation_key: str) -> None:
            deliver(
                transport=transport,
                thread_store=self.store,
                team_id=self.team.id,
                configuration_id=str(self.configuration.id),
                evaluation_key=evaluation_key,
                target=TARGET,
                destination_id=None,
                announcement=_announcement(),
            )

        with patch("products.alerts_platform.backend.delivery.dispatch.alert_snapshot", return_value=None):
            assert late("eval-1") == LateImageResult(edited=0, waiting=1)
            send("eval-1")
            send("eval-2")
            assert late("eval-1") == LateImageResult(edited=1, waiting=0)
            assert late("eval-1") == LateImageResult(edited=1, waiting=0)
            assert late("eval-2") == LateImageResult(edited=0, waiting=0)

        assert len(transport.images) == 1
        claim = self.store.claim(self._key(), "eval-3")
        assert claim is not None and claim.handle is not None
        assert claim.handle.root_content == {"text": "Fired", "image": "chart"}
