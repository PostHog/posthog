import base64
from io import StringIO
from typing import Any

from posthog.test.base import APIBaseTest, ClickhouseTestMixin, _create_person, flush_persons_and_events
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.test import override_settings

from cryptography.fernet import Fernet
from parameterized import parameterized

from posthog.api.capture import CaptureInternalResult
from posthog.helpers.encrypted_fields import EncryptedFieldMixin
from posthog.models.integration import Integration
from posthog.models.person import Person
from posthog.models.person.util import get_persons_by_uuids
from posthog.redis import get_client

from products.workflows.backend.management.commands.rewrap_push_tokens import STOP_KEY

PRIMARY_KEY = "p" * 32
OLD_KEY = "o" * 32
RETIRED_KEY = "r" * 32
APP_KEY = "$device_push_subscription_com.example.app"


def _fernet(key: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(key.encode()))


@override_settings(ENCRYPTION_SALT_KEYS=[PRIMARY_KEY, OLD_KEY])
class TestRewrapPushTokens(ClickhouseTestMixin, APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        Integration.objects.create(team=self.team, kind="apns", config={"bundle_id": "com.example.app"})
        _create_person(
            team=self.team,
            distinct_ids=["old"],
            properties={f"{APP_KEY}:a": _fernet(OLD_KEY).encrypt(b"old-token").decode(), "email": "a@example.com"},
        )
        _create_person(
            team=self.team,
            distinct_ids=["primary"],
            properties={f"{APP_KEY}:b": _fernet(PRIMARY_KEY).encrypt(b"primary-token").decode()},
        )
        _create_person(
            team=self.team,
            distinct_ids=["unreadable"],
            properties={f"{APP_KEY}:c": _fernet(RETIRED_KEY).encrypt(b"lost-token").decode()},
        )
        flush_persons_and_events()
        get_client().delete(STOP_KEY)
        self.addCleanup(get_client().delete, STOP_KEY)

    def _run(self, *args: str, person_processing_disabled: bool = False) -> tuple[list[dict[str, Any]], str]:
        captured: list[dict[str, Any]] = []

        def capture(*, events: list[dict[str, Any]], **kwargs: Any) -> CaptureInternalResult:
            captured.extend(events)
            uuids = [e["event_uuid"] for e in events]
            if person_processing_disabled:
                return CaptureInternalResult(
                    status_code=200,
                    warnings=uuids,
                    results={u: {"details": "person_processing_disabled"} for u in uuids},
                )
            return CaptureInternalResult(status_code=200, ok=uuids)

        out = StringIO()
        with patch(
            "products.workflows.backend.management.commands.rewrap_push_tokens.capture_batch_internal",
            side_effect=capture,
        ):
            call_command("rewrap_push_tokens", *args, stdout=out)
        return captured, out.getvalue()

    def test_re_emits_only_tokens_off_the_primary_key(self) -> None:
        captured, out = self._run("--live-run")

        assert [(e["distinct_id"], list(e["properties"]["$set"])) for e in captured] == [("old", [f"{APP_KEY}:a"])]
        assert _fernet(PRIMARY_KEY).decrypt(captured[0]["properties"]["$set"][f"{APP_KEY}:a"].encode()) == b"old-token"
        assert captured[0]["options"] == {"process_person_profile": True}
        assert captured[0]["properties"]["$update_person_last_seen_at"] is False
        assert "re-emitted=1 unreadable=1 failed=0" in out

    def test_skips_a_token_removed_after_the_scan(self) -> None:
        # The persons store has the logout; ClickHouse still shows the token.
        def logout_then_lookup(team_id: int, uuids: list[str], **kwargs: Any) -> list[Person]:
            persons = get_persons_by_uuids(team_id, uuids, **kwargs)
            for person in persons:
                person.properties = {}
            return persons

        with patch(
            "products.workflows.backend.management.commands.rewrap_push_tokens.get_persons_by_uuids",
            side_effect=logout_then_lookup,
        ):
            captured, out = self._run("--live-run")

        assert captured == []
        assert "re-emitted=0 unreadable=1 failed=0 changed=1" in out

    @parameterized.expand([("--batch-size", "0"), ("--batch-size", "10001"), ("--team-id", "0")])
    def test_refuses_an_out_of_range_option(self, option: str, value: str) -> None:
        with self.assertRaises(CommandError):
            self._run(option, value)

    def test_counts_a_skipped_person_update_as_failed(self) -> None:
        _, out = self._run("--live-run", person_processing_disabled=True)

        assert "re-emitted=0 unreadable=1 failed=1" in out

    def test_counts_a_person_with_no_distinct_id_as_failed(self) -> None:
        with patch(
            "products.workflows.backend.management.commands.rewrap_push_tokens.get_persons_by_uuids", return_value=[]
        ):
            captured, out = self._run("--live-run")

        assert captured == []
        assert "re-emitted=0 unreadable=1 failed=1" in out

    def test_leaves_a_token_on_a_legacy_secret_key_alone(self) -> None:
        legacy = Fernet(EncryptedFieldMixin().keys[-1])
        _create_person(
            team=self.team,
            distinct_ids=["legacy"],
            properties={f"{APP_KEY}:d": legacy.encrypt(b"planted-token").decode()},
        )
        flush_persons_and_events()

        captured, out = self._run("--live-run")

        assert [e["distinct_id"] for e in captured] == ["old"]
        assert "unreadable=2" in out

    @parameterized.expand([("dry_run", (), False), ("kill_switch", ("--live-run",), True)])
    def test_emits_nothing(self, _name: str, args: tuple[str, ...], stopped: bool) -> None:
        if stopped:
            get_client().set(STOP_KEY, "1")

        captured, out = self._run(*args)

        assert captured == []
        assert ("stopped" in out) is stopped
