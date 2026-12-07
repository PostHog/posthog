import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import patch

from parameterized import parameterized
from prometheus_client import REGISTRY

from posthog.redis import get_client

from products.security.backend.facade.enums import Surface
from products.security.backend.logic import snapshot
from products.security.backend.logic.snapshot import (
    Snapshot,
    SnapshotUnavailable,
    current_snapshot,
    last_synced_at,
    mark_synced,
    reset_memo,
    stored_version,
    write_snapshot,
)

RULE = {
    "id": "r1",
    "targetType": "email",
    "targetValue": "x@example.com",
    "effect": "block",
    "scope": "signup",
    "expiresAt": None,
}


class TestSnapshot(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        reset_memo()

    @parameterized.expand(
        [("expired",), ("future",), ("missing",), ("malformed",), ("wrong_version",), ("wrong_digest",)]
    )
    def test_strict_confirmation_expiry_preserves_legacy_rules(self, case: str) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            assert current_snapshot(require_available=True).rule_count == 1
            if case == "expired":
                frozen.shift(snapshot.MAX_CONFIRMATION_AGE_SECONDS)
                assert current_snapshot(require_available=True).rule_count == 1
                frozen.shift(1)
            elif case == "missing":
                get_client().delete(snapshot.CONFIRMED_AT_KEY)
                frozen.shift(snapshot.MEMO_TTL_SECONDS)
            else:
                raw_confirmation = get_client().get(snapshot.CONFIRMED_AT_KEY)
                assert isinstance(raw_confirmation, (str, bytes))
                value = json.loads(raw_confirmation)
                if case == "future":
                    value["at"] = 9999999999
                elif case == "wrong_version":
                    value["version"] = "different"
                elif case == "wrong_digest":
                    value["digest"] = "different"
                get_client().set(snapshot.CONFIRMED_AT_KEY, "invalid" if case == "malformed" else json.dumps(value))
                frozen.shift(snapshot.MEMO_TTL_SECONDS)
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            assert current_snapshot().rule_count == 1

    def test_empty_until_written(self) -> None:
        assert current_snapshot().rule_count == 0
        assert stored_version() is None

    @parameterized.expand(
        [
            ("missing", None),
            ("unreadable", "{"),
            ("incomplete", [RULE, "junk"]),
            ("unknown_target", [{**RULE, "targetType": "future_target"}]),
            ("unknown_scope", [{**RULE, "scope": "future_scope"}]),
            ("unknown_effect", [{**RULE, "effect": "future_effect"}]),
            ("invalid_user_uuid", [{**RULE, "targetType": "user_uuid", "targetValue": "not-a-uuid"}]),
            ("invalid_organization_id", [{**RULE, "targetType": "organization_id", "targetValue": "not-a-uuid"}]),
            ("tagged_email_root", [{**RULE, "targetType": "email_root", "targetValue": "x+mail@example.com"}]),
            ("dotted_gmail_root", [{**RULE, "targetType": "email_root", "targetValue": "first.last@gmail.com"}]),
            ("invalid_email_root", [{**RULE, "targetType": "email_root", "targetValue": "not-an-address"}]),
            ("domain_only_email", [{**RULE, "targetValue": "example.org"}]),
            ("missing_local_email", [{**RULE, "targetValue": "@example.org"}]),
            ("missing_domain_email", [{**RULE, "targetValue": "mailbox@"}]),
            ("internal_space_email", [{**RULE, "targetValue": "first last@example.org"}]),
            ("domain_only_email_root", [{**RULE, "targetType": "email_root", "targetValue": "example.org"}]),
            ("missing_local_email_root", [{**RULE, "targetType": "email_root", "targetValue": "@example.org"}]),
            ("missing_domain_email_root", [{**RULE, "targetType": "email_root", "targetValue": "mailbox@"}]),
            (
                "internal_space_email_root",
                [{**RULE, "targetType": "email_root", "targetValue": "first last@example.org"}],
            ),
            ("overlong_email", [{**RULE, "targetValue": "a" * 243 + "@example.com"}]),
            ("overlong_email_root", [{**RULE, "targetType": "email_root", "targetValue": "a" * 243 + "@example.com"}]),
            ("prefixed_domain", [{**RULE, "targetType": "email_domain", "targetValue": "@example.com"}]),
            ("address_domain", [{**RULE, "targetType": "email_domain", "targetValue": "x@example.com"}]),
            ("slash_domain", [{**RULE, "targetType": "email_domain", "targetValue": "example.test/path"}]),
            ("control_domain", [{**RULE, "targetType": "email_domain", "targetValue": "exam\x00ple.test"}]),
            ("empty_label_domain", [{**RULE, "targetType": "email_domain", "targetValue": "example..test"}]),
            ("overlong_label_domain", [{**RULE, "targetType": "email_domain", "targetValue": "a" * 64 + ".test"}]),
            ("unsupported_combination", [{**RULE, "effect": "exempt"}]),
            (
                "restricted_target",
                [{**RULE, "targetType": "everyone", "targetValue": "", "effect": "exempt", "scope": "signup_risk"}],
            ),
        ]
    )
    def test_strict_read_rejects_unavailable_rules(self, _name: str, payload: str | list | None) -> None:
        if isinstance(payload, list):
            write_snapshot("v1", payload)
        elif payload is not None:
            get_client().set(snapshot.VERSION_KEY, "v1")
            get_client().set(snapshot.SNAPSHOT_KEY, payload)
        current_snapshot()
        with self.assertRaises(SnapshotUnavailable):
            current_snapshot(require_available=True)

    @parameterized.expand(
        [
            ("duplicate_id",),
            ("duplicate_unreadable_id",),
            ("missing_id",),
            ("malformed_id",),
            ("missing_digest",),
            ("mismatched_digest",),
        ]
    )
    def test_integrity_failure_denies_every_strict_surface(self, case: str) -> None:
        extra: dict[str, object] = {**RULE, "id": "r2"}
        if case.startswith("duplicate"):
            extra["id"] = RULE["id"]
            if case == "duplicate_unreadable_id":
                extra.update(targetType="ip", targetValue="203.0.113.7/24")
        elif case == "missing_id":
            extra.pop("id")
        elif case == "malformed_id":
            extra["id"] = []
        write_snapshot("v1", [RULE, extra])
        if case == "missing_digest":
            get_client().delete(snapshot.DIGEST_KEY)
        elif case == "mismatched_digest":
            get_client().set(snapshot.DIGEST_KEY, "invalid")
        for surface in Surface:
            with self.subTest(surface=surface), self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True, surface=surface)
        assert current_snapshot().rule_count >= 1
        assert stored_version() is None

    def test_same_version_partial_rules_preserve_the_legacy_memo(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            original = current_snapshot(require_available=True)
            write_snapshot("v1", [RULE, {**RULE, "id": "r2", "targetType": "asn"}])
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True, surface=Surface.APP)
            assert current_snapshot() is original
            assert stored_version() is None

    def test_strict_read_rechecks_availability_within_the_legacy_memo_window(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [])
            assert current_snapshot(require_available=True).rule_count == 0
            with patch.object(snapshot, "get_client", side_effect=ConnectionError("down")):
                frozen.shift(29)
                assert current_snapshot().version == "v1"
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)
                assert current_snapshot().version == "v1"
            frozen.shift(30)
            assert current_snapshot(require_available=True).version == "v1"

    @parameterized.expand(
        [
            ("maximum_email", "email", "a" * 242 + "@example.com"),
            ("maximum_email_root", "email_root", "a" * 242 + "@example.com"),
            ("domain", "email_domain", "example.test"),
            ("subdomain", "email_domain", "sub.example.test"),
            ("hyphenated_domain", "email_domain", "sub-domain.example.test"),
            ("punycode_domain", "email_domain", "xn--bcher-kva.example"),
            ("unicode_domain", "email_domain", "bücher.example"),
        ]
    )
    def test_strict_read_accepts_supported_address_targets(self, _name: str, target_type: str, value: str) -> None:
        write_snapshot("v1", [{**RULE, "targetType": target_type, "targetValue": value}])
        assert current_snapshot(require_available=True).rule_count == 1

    @parameterized.expand([("strict", True, False), ("legacy", False, False), ("cold_legacy", False, True)])
    def test_expired_snapshot_refresh_is_shared_by_concurrent_callers(
        self, _name: str, strict: bool, cold: bool
    ) -> None:
        client = get_client()
        original_mget = client.mget
        waiting, release = threading.Event(), threading.Event()
        started = [threading.Event() for _ in range(8)]
        reads = 0

        def delayed_mget(*keys: str) -> object:
            nonlocal reads
            reads += 1
            result = original_mget(*keys)
            waiting.set()
            assert release.wait(5)
            return result

        def read(index: int) -> Snapshot:
            started[index].set()
            return current_snapshot(require_available=strict)

        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [])
            if not cold:
                assert current_snapshot(require_available=strict).version == "v1"
            frozen.shift(31)
            write_snapshot("v2", [RULE])
            with (
                self.settings(REDIS_SOCKET_TIMEOUT_SECONDS=5, REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS=5),
                patch.object(snapshot, "READ_TIMEOUT_SECONDS", 5),
                patch.object(snapshot, "get_client", return_value=client),
                patch.object(client, "mget", side_effect=delayed_mget),
                ThreadPoolExecutor(max_workers=8) as pool,
            ):
                futures = [pool.submit(read, index) for index in range(8)]
                try:
                    assert waiting.wait(5)
                    assert all(event.wait(5) for event in started)
                finally:
                    release.set()
                assert [future.result(timeout=5).version for future in futures] == ["v2"] * 8
                assert reads == 1

    @parameterized.expand([("legacy", False), ("strict", True)])
    def test_inflight_refresh_bounds_strict_wait_and_keeps_legacy_readers_moving(
        self, _name: str, owner_strict: bool
    ) -> None:
        client = get_client()
        original_mget = client.mget
        waiting, release = threading.Event(), threading.Event()

        def delayed_mget(*keys: str) -> object:
            result = original_mget(*keys)
            waiting.set()
            assert release.wait(10)
            return result

        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            original = current_snapshot(require_available=True)
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            write_snapshot("v2", [RULE, {**RULE, "id": "r2"}])
            with (
                self.settings(REDIS_SOCKET_TIMEOUT_SECONDS=0, REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS=0),
                patch.object(snapshot, "get_client", return_value=client),
                patch.object(snapshot, "READ_TIMEOUT_SECONDS", 0),
                patch.object(client, "mget", side_effect=delayed_mget),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                owner = pool.submit(current_snapshot, require_available=owner_strict)
                try:
                    assert waiting.wait(5)
                    strict = pool.submit(current_snapshot, require_available=True)
                    with self.assertRaises(SnapshotUnavailable):
                        strict.result(timeout=5)
                    legacy = pool.submit(current_snapshot)
                    assert legacy.result(timeout=5) is original
                finally:
                    release.set()
                assert owner.result(timeout=5).version == "v2"
                assert current_snapshot(require_available=True).rule_count == 2

    def test_reset_cannot_be_undone_by_an_inflight_refresh(self) -> None:
        client = get_client()
        original_mget = client.mget
        waiting, release = threading.Event(), threading.Event()

        def delayed_mget(*keys: str) -> object:
            result = original_mget(*keys)
            waiting.set()
            assert release.wait(5)
            return result

        write_snapshot("v1", [])
        with (
            patch.object(snapshot, "get_client", return_value=client),
            patch.object(client, "mget", side_effect=delayed_mget),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(current_snapshot, require_available=True)
            try:
                assert waiting.wait(5)
                reset_memo()
                client.delete(snapshot.SNAPSHOT_KEY)
            finally:
                release.set()
            with self.assertRaises(SnapshotUnavailable):
                future.result(timeout=5)
        with self.assertRaises(SnapshotUnavailable):
            current_snapshot(require_available=True)

    def test_slow_failure_is_shared_from_its_completion_time(self) -> None:
        client = get_client()
        waiting, release = threading.Event(), threading.Event()
        started = [threading.Event() for _ in range(8)]
        reads = 0

        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:

            def unavailable(*keys: str) -> object:
                nonlocal reads
                reads += 1
                waiting.set()
                assert release.wait(5)
                frozen.shift(snapshot.MEMO_TTL_SECONDS + 1)
                raise ConnectionError("unavailable")

            def read(index: int) -> None:
                started[index].set()
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)

            with (
                patch.object(snapshot, "get_client", return_value=client),
                patch.object(client, "mget", side_effect=unavailable),
                ThreadPoolExecutor(max_workers=8) as pool,
            ):
                futures = [pool.submit(read, index) for index in range(8)]
                try:
                    assert waiting.wait(5)
                    assert all(event.wait(5) for event in started)
                finally:
                    release.set()
                for future in futures:
                    future.result(timeout=5)
                assert reads == 1
                frozen.shift(snapshot.MEMO_TTL_SECONDS - 1)
                read(0)
                assert reads == 1
                frozen.shift(1)
                read(0)
                assert reads == 2

    def test_slow_legacy_failure_does_not_extend_the_legacy_memo_window(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            assert current_snapshot().version == "v1"
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            client = get_client()

            def unavailable(*args: object) -> object:
                frozen.shift(20)
                raise ConnectionError("unavailable")

            with (
                patch.object(snapshot, "get_client", return_value=client),
                patch.object(client, "eval", side_effect=unavailable),
            ):
                assert current_snapshot().version == "v1"
            write_snapshot("v2", [RULE, {**RULE, "id": "r2"}])
            frozen.shift(9)
            assert current_snapshot().version == "v1"
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            frozen.shift(1)
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            assert current_snapshot().version == "v2"
            assert current_snapshot(require_available=True).rule_count == 2

    @parameterized.expand([(0,), (snapshot.MEMO_TTL_SECONDS,)])
    def test_unchanged_payload_reuses_the_parsed_snapshot(self, elapsed: int) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            initial = current_snapshot(require_available=True)
            frozen.shift(elapsed)
            client = get_client()
            with (
                patch.object(snapshot, "get_client", return_value=client),
                patch.object(client, "mget", side_effect=AssertionError("Unchanged rules must not transfer the body")),
            ):
                assert current_snapshot(require_available=True) is initial
            write_snapshot("v1", [RULE, {**RULE, "id": "r2"}])
            frozen.shift(elapsed)
            updated = current_snapshot(require_available=True)
            assert updated is not initial
            assert updated.rule_count == 2

    @parameterized.expand(
        [
            ("lost", None),
            ("corrupt", "{"),
            ("mismatched", '{"version":"v2","rules":[]}'),
            ("wrong_type", ["unreadable"]),
        ]
    )
    def test_snapshot_damage_cannot_replace_verified_rules(self, _name: str, raw: str | list[str] | None) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            original = current_snapshot(require_available=True)
            if raw is None:
                get_client().delete(snapshot.SNAPSHOT_KEY)
            elif isinstance(raw, list):
                get_client().delete(snapshot.SNAPSHOT_KEY)
                get_client().rpush(snapshot.SNAPSHOT_KEY, *raw)
            else:
                get_client().set(snapshot.SNAPSHOT_KEY, raw)
            frozen.shift(30)
            if isinstance(raw, str):
                assert current_snapshot(require_available=True) is original
            else:
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)
            assert current_snapshot() is original
            assert stored_version() is None
            reset_memo()
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            write_snapshot("v2", [])
            frozen.shift(30)
            assert current_snapshot(require_available=True).version == "v2"

    def test_legacy_snapshot_without_a_digest_needs_a_trusted_republish(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            get_client().delete(snapshot.DIGEST_KEY)
            assert current_snapshot().rule_count == 1
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            assert stored_version() is None
            write_snapshot("v1", [RULE])
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            assert current_snapshot(require_available=True).rule_count == 1

    @parameterized.expand(
        [
            ("warm", False, None),
            ("cold", True, None),
            ("warm_unreadable", False, "utf8"),
            ("cold_unreadable", True, "utf8"),
            ("warm_wrong_type", False, "type"),
            ("cold_wrong_type", True, "type"),
        ]
    )
    def test_old_writer_rules_remain_legacy_only(self, _name: str, cold: bool, digest_damage: str | None) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            assert current_snapshot(require_available=True).rule_count == 1
            get_client().mset(
                {
                    snapshot.VERSION_KEY: "v2",
                    snapshot.SNAPSHOT_KEY: json.dumps({"version": "v2", "rules": [RULE, {**RULE, "id": "r2"}]}),
                }
            )
            if digest_damage == "utf8":
                get_client().set(snapshot.DIGEST_KEY, b"\xff")
            elif digest_damage == "type":
                get_client().delete(snapshot.DIGEST_KEY)
                get_client().rpush(snapshot.DIGEST_KEY, "damaged")
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            if cold:
                reset_memo()
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            assert current_snapshot().rule_count == 2
            assert current_snapshot().version == "v2"
            assert stored_version() is None

    @parameterized.expand([("warm", False), ("cold", True)])
    def test_short_strict_timeout_does_not_replace_the_legacy_read_budget(self, _name: str, cold: bool) -> None:
        client = get_client()

        def client_for_budget(**timeouts: float) -> object:
            if timeouts:
                raise ConnectionError("Short read budget exhausted")
            return client

        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            if not cold:
                assert current_snapshot(require_available=True).rule_count == 1
            write_snapshot("v2", [RULE, {**RULE, "id": "r2"}])
            frozen.shift(snapshot.MEMO_TTL_SECONDS)
            with patch.object(snapshot, "get_client", side_effect=client_for_budget):
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)
                assert current_snapshot().rule_count == 2
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)
                assert current_snapshot().version == "v2"

    @parameterized.expand([("corrupt_timestamp", False), ("timestamp_read_failure", True)])
    def test_sync_telemetry_failure_does_not_invalidate_policy(self, _name: str, read_failure: bool) -> None:
        write_snapshot("v1", [])
        client = get_client()
        client.set(snapshot.LAST_SYNC_KEY, "not-a-date")
        with patch.object(snapshot, "get_client", return_value=client):
            if read_failure:
                with patch.object(client, "get", side_effect=ConnectionError("down")):
                    assert current_snapshot(require_available=True).version == "v1"
            else:
                assert current_snapshot(require_available=True).version == "v1"

    def test_write_counts_readable_rules_and_skips_the_rest(self) -> None:
        outcome = write_snapshot("v1", [RULE, "junk", {"id": "r2"}])
        assert (outcome.applied, outcome.rule_count) == (True, 1)
        assert stored_version() is None
        assert current_snapshot().rule_count == 1

    def test_memo_rechecks_the_version_every_30_seconds(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            assert current_snapshot().version == "v1"
            write_snapshot("v2", [RULE, {**RULE, "id": "r2"}])
            assert current_snapshot().version == "v1"
            frozen.shift(31)
            assert current_snapshot().version == "v2"
            assert current_snapshot().rule_count == 2

    def test_redis_errors_and_flushes_keep_the_memo(self) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            write_snapshot("v1", [RULE])
            assert current_snapshot().version == "v1"
            get_client().flushdb()
            frozen.shift(31)
            assert current_snapshot().version == "v1"
            frozen.shift(31)
            with patch.object(snapshot, "get_client", side_effect=ConnectionError("down")):
                assert current_snapshot().version == "v1"

    @parameterized.expand(
        [
            ("legacy_verified", False, True),
            ("strict_verified", True, True),
            ("legacy_unverified", False, False),
            ("strict_unverified", True, False),
        ]
    )
    @time_machine.travel("2026-09-17T12:00:10Z", tick=False)
    def test_last_synced_at_and_reader_metric(self, _name: str, strict: bool, verified: bool) -> None:
        assert last_synced_at() is None
        when = datetime(2026, 9, 17, 12, tzinfo=UTC)
        mark_synced(when)
        assert last_synced_at() == when
        write_snapshot("v1", [])
        if not verified:
            get_client().delete(snapshot.DIGEST_KEY)
        snapshot.LAST_SYNC_GAUGE.set(0)
        if strict and not verified:
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
        else:
            assert current_snapshot(require_available=strict).version == "v1"
        assert REGISTRY.get_sample_value(
            "posthog_security_access_rules_last_sync_timestamp_seconds"
        ) == when.timestamp() + (10 if strict else 0)

    def test_stored_payload_is_json(self) -> None:
        write_snapshot("v1", [RULE])
        raw = get_client().get(snapshot.SNAPSHOT_KEY)
        assert raw is not None
        payload = json.loads(raw)
        assert payload == {"version": "v1", "rules": [RULE]}

    def test_older_generated_at_does_not_clobber_the_newer_snapshot(self) -> None:
        write_snapshot("v1", [RULE], generated_at_ms=2000)
        # The dropped write parses a different rule count than the stored one, so this also
        # proves a dropped write's rule_count is None rather than the rejected value.
        outcome = write_snapshot("v0", [], generated_at_ms=1000)
        assert (outcome.applied, outcome.rule_count) == (False, None)
        assert stored_version() == "v1"
        assert current_snapshot().rule_count == 1

    def test_equal_generated_at_applies_idempotently(self) -> None:
        write_snapshot("v1", [RULE], generated_at_ms=2000)
        outcome = write_snapshot("v1", [RULE], generated_at_ms=2000)
        assert outcome.applied is True
        assert stored_version() == "v1"

    def test_flushed_generated_at_key_applies_the_next_write_regardless_of_its_value(self) -> None:
        write_snapshot("v1", [RULE], generated_at_ms=5000)
        get_client().delete(snapshot.GENERATED_AT_KEY)
        outcome = write_snapshot("v2", [RULE], generated_at_ms=1000)
        assert outcome.applied is True
        assert stored_version() == "v2"

    @parameterized.expand([("legacy_first", False), ("strict_first", True)])
    def test_slow_sync_telemetry_does_not_block_other_policy_readers(self, _name: str, strict_first: bool) -> None:
        client = get_client()
        original_get = client.get
        waiting, release = threading.Event(), threading.Event()

        def delayed_get(key: str) -> object:
            if key == snapshot.LAST_SYNC_KEY:
                waiting.set()
                assert release.wait(5)
            return original_get(key)

        write_snapshot("v1", [RULE])
        with (
            patch.object(snapshot, "get_client", return_value=client),
            patch.object(client, "get", side_effect=delayed_get),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(current_snapshot, require_available=strict_first)
            try:
                if strict_first:
                    assert first.result(timeout=1).version == "v1"
                else:
                    assert waiting.wait(5)
                assert write_snapshot("v2", [RULE, {**RULE, "id": "r2"}]).applied
                second = pool.submit(current_snapshot, require_available=True)
                assert second.result(timeout=1).version == "v2"
            finally:
                release.set()
            assert first.result(timeout=5).version == "v1"
