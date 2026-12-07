import json
import time

import time_machine
from posthog.test.base import BaseTest
from unittest.mock import MagicMock, patch

from django.test import override_settings

import jwt as pyjwt
import requests
import responses
from parameterized import parameterized

from posthog.redis import get_client

from products.security.backend.logic.snapshot import (
    CONFIRMED_AT_KEY,
    DIGEST_KEY,
    MAX_CONFIRMATION_AGE_SECONDS,
    SNAPSHOT_KEY,
    SnapshotUnavailable,
    current_snapshot,
    last_synced_at,
    reset_memo,
    stored_version,
    write_snapshot,
)
from products.security.backend.logic.sync import InvalidSnapshot, sync_access_rules

RULE = {
    "id": "r1",
    "targetType": "email",
    "targetValue": "x@example.com",
    "effect": "block",
    "scope": "signup",
    "expiresAt": None,
}
GENERATED_AT = "2026-09-17T12:00:00Z"
HUB = {
    "SECURITY_HUB_URL": "https://hub.example.com/",
    "SECURITY_HUB_REGION": "us",
    "SECURITY_HUB_OUTBOUND_JWT_SECRETS": ["out-us"],
}


def _response(status: int, body: object = None) -> MagicMock:
    response = MagicMock(status_code=status)
    response.headers = {}
    response.json.return_value = body
    response.raise_for_status.side_effect = None if status < 400 else requests.HTTPError(str(status), response=response)
    return response


@override_settings(**HUB)
class TestSync(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        reset_memo()

    @patch("products.security.backend.logic.sync.requests.get")
    def test_first_pull_stores_rules_and_sends_a_region_token(self, get: MagicMock) -> None:
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        result = sync_access_rules()
        assert (result.status, result.rule_count) == ("updated", 1)
        assert stored_version() == "v1"
        assert last_synced_at() is not None
        assert current_snapshot().rule_count == 1

        (url,), kwargs = get.call_args
        assert url == "https://hub.example.com/webhooks/access-rules/snapshot"
        assert kwargs["params"] == {"region": "us"}
        assert kwargs["timeout"] == 10
        assert "If-None-Match" not in kwargs["headers"]
        assert kwargs["headers"]["Cache-Control"] == "no-cache"
        token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        claims = pyjwt.decode(token, "out-us", algorithms=["HS256"], audience="posthog:security_hub:rules")
        assert claims["op"] == "rules:read"

    @patch("products.security.backend.logic.sync.requests.get")
    def test_a_write_older_than_the_stored_generated_at_reports_stale_not_updated(self, get: MagicMock) -> None:
        write_snapshot("v-current", [RULE], generated_at_ms=10**15)
        # The dropped fetch has a different rule count than the stored write, so a bug that
        # forwards the rejected count instead of None would show up as a value, not a coincidence.
        get.return_value = _response(
            200,
            {
                "version": "v-late",
                "region": "us",
                "rules": [RULE, {**RULE, "id": "r2"}],
                "generatedAt": GENERATED_AT,
            },
        )
        result = sync_access_rules()
        assert (result.status, result.rule_count) == ("stale", None)
        assert stored_version() == "v-current"
        # The hub still answered, so contact with it counts as successful.
        assert last_synced_at() is not None

    @patch("products.security.backend.logic.sync.requests.get")
    def test_unchanged_snapshot_sends_the_etag_and_keeps_rules(self, get: MagicMock) -> None:
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        sync_access_rules()
        get.return_value = _response(304)
        assert sync_access_rules().status == "unchanged"
        assert get.call_args.kwargs["headers"]["If-None-Match"] == '"v1"'
        assert stored_version() == "v1"

    @parameterized.expand(
        [
            ("foreign_host", 302, "https://other.example.com/snapshot"),
            ("cleartext", 307, "http://hub.example.com/snapshot"),
            ("unexpected_success", 201, None),
        ]
    )
    def test_only_direct_snapshot_responses_can_renew_confirmation(
        self, _name: str, status: int, location: str | None
    ) -> None:
        with (
            time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen,
            responses.RequestsMock(assert_all_requests_are_fired=False) as http,
        ):
            write_snapshot("v1", [RULE], generated_at_ms=1000)
            original_confirmation = get_client().get(CONFIRMED_AT_KEY)
            frozen.shift(MAX_CONFIRMATION_AGE_SECONDS + 1)
            http.get(
                "https://hub.example.com/webhooks/access-rules/snapshot",
                status=status,
                headers={"Location": location} if location else {},
                json={"version": "v2", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT},
            )
            if location:
                http.get(location, status=304)
            with self.assertRaises(InvalidSnapshot):
                sync_access_rules()
            assert len(http.calls) == 1
            assert stored_version() == "v1"
            assert get_client().get(CONFIRMED_AT_KEY) == original_confirmation
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)

    @parameterized.expand([("unchanged",), ("replaced_during_304",), ("stale_200",)])
    @patch("products.security.backend.logic.sync.requests.get")
    def test_confirmation_only_renews_the_validated_revision(self, case: str, get: MagicMock) -> None:
        with time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen:
            get.return_value = _response(
                200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
            )
            sync_access_rules()
            frozen.shift(MAX_CONFIRMATION_AGE_SECONDS + 1)
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)
            original_confirmation = get_client().get(CONFIRMED_AT_KEY)
            if case == "unchanged":
                get.return_value = _response(304)
                assert sync_access_rules().status == "unchanged"
                reset_memo()
                assert current_snapshot(require_available=True).version == "v1"
            elif case == "replaced_during_304":

                def replace_snapshot(*args: object, **kwargs: object) -> MagicMock:
                    write_snapshot("v2", [RULE], confirmed_at=time.time() - MAX_CONFIRMATION_AGE_SECONDS - 1)
                    return _response(304)

                get.side_effect = replace_snapshot
                with self.assertRaises(InvalidSnapshot):
                    sync_access_rules()
                reset_memo()
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)
            else:
                get.return_value = _response(
                    200, {"version": "older", "region": "us", "rules": [], "generatedAt": "2026-09-17T11:00:00Z"}
                )
                assert sync_access_rules().status == "stale"
                assert get_client().get(CONFIRMED_AT_KEY) == original_confirmation
                reset_memo()
                with self.assertRaises(SnapshotUnavailable):
                    current_snapshot(require_available=True)

    @parameterized.expand([(status, age) for status in (200, 304) for age in ("60", "1801", "-1", "invalid")])
    def test_cached_responses_cannot_extend_confirmation_by_their_age(self, status: int, age: str) -> None:
        with (
            time_machine.travel("2026-09-17T12:00:00Z", tick=False) as frozen,
            responses.RequestsMock() as http,
        ):
            write_snapshot("v1", [RULE], generated_at_ms=1000)
            original_confirmation = get_client().get(CONFIRMED_AT_KEY)
            frozen.shift(MAX_CONFIRMATION_AGE_SECONDS + 1)
            http.get(
                "https://hub.example.com/webhooks/access-rules/snapshot",
                status=status,
                headers={"Age": age},
                json={"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
                if status == 200
                else None,
            )
            if age == "60":
                assert sync_access_rules().status == ("updated" if status == 200 else "unchanged")
                assert current_snapshot(require_available=True).version == "v1"
                frozen.shift(MAX_CONFIRMATION_AGE_SECONDS - 60 + 1)
            else:
                with self.assertRaises(InvalidSnapshot):
                    sync_access_rules()
                assert get_client().get(CONFIRMED_AT_KEY) == original_confirmation
            with self.assertRaises(SnapshotUnavailable):
                current_snapshot(require_available=True)

    @parameterized.expand(
        [
            ("missing", None),
            ("missing_digest", None),
            ("confirmation_missing", None),
            ("confirmation_wrong_type", None),
            ("confirmation_malformed", None),
            ("confirmation_future", None),
            ("unreadable", "{"),
            ("changed_body", '{"version":"v1","rules":[]}'),
            ("unsupported", {**RULE, "scope": "future"}),
        ]
    )
    @patch("products.security.backend.logic.sync.requests.get")
    def test_unusable_snapshot_is_fetched_without_an_etag(
        self, _name: str, raw: str | dict | None, get: MagicMock
    ) -> None:
        write_snapshot("v1", [raw] if isinstance(raw, dict) else [RULE], generated_at_ms=1000)
        if _name.startswith("confirmation_"):
            if _name == "confirmation_future":
                raw_confirmation = get_client().get(CONFIRMED_AT_KEY)
                assert isinstance(raw_confirmation, (str, bytes))
                confirmation = json.loads(raw_confirmation)
                get_client().set(CONFIRMED_AT_KEY, json.dumps({**confirmation, "at": time.time() + 3600}))
            else:
                get_client().delete(CONFIRMED_AT_KEY)
                if _name == "confirmation_wrong_type":
                    get_client().lpush(CONFIRMED_AT_KEY, "invalid")
                elif _name == "confirmation_malformed":
                    get_client().set(CONFIRMED_AT_KEY, "invalid")
        elif _name == "missing_digest":
            get_client().delete(DIGEST_KEY)
        elif raw is None:
            get_client().delete(SNAPSHOT_KEY)
        elif isinstance(raw, str):
            get_client().set(SNAPSHOT_KEY, raw)
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        assert sync_access_rules().status == "updated"
        assert "If-None-Match" not in get.call_args.kwargs["headers"]
        assert current_snapshot(require_available=True).rule_count == 1

    @patch("products.security.backend.logic.sync.requests.get")
    def test_parser_depth_failure_fetches_a_full_replacement(self, get: MagicMock) -> None:
        write_snapshot("v1", [RULE], generated_at_ms=1000)
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        with patch("products.security.backend.logic.snapshot.json.loads", side_effect=RecursionError):
            assert sync_access_rules().status == "updated"
        assert "If-None-Match" not in get.call_args.kwargs["headers"]
        assert current_snapshot(require_available=True).rule_count == 1

    @parameterized.expand(
        [
            ("wrong region", {"version": "v2", "region": "eu", "rules": []}),
            ("no rules list", {"version": "v2", "region": "us", "rules": "x"}),
            ("no version", {"region": "us", "rules": []}),
            ("no generatedAt", {"version": "v2", "region": "us", "rules": []}),
            ("unparseable generatedAt", {"version": "v2", "region": "us", "rules": [], "generatedAt": "not-a-date"}),
            (
                "naive generatedAt",
                {"version": "v2", "region": "us", "rules": [], "generatedAt": "2026-09-17T12:00:00"},
            ),
        ]
    )
    @patch("products.security.backend.logic.sync.requests.get")
    def test_bad_bodies_raise_and_keep_the_stored_snapshot(self, _name: str, body: dict, get: MagicMock) -> None:
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        sync_access_rules()
        get.return_value = _response(200, body)
        with self.assertRaises(InvalidSnapshot):
            sync_access_rules()
        assert stored_version() == "v1"

    @patch("products.security.backend.logic.sync.requests.get")
    def test_hub_errors_raise_and_keep_the_stored_snapshot(self, get: MagicMock) -> None:
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        sync_access_rules()
        get.return_value = _response(503)
        with self.assertRaises(requests.HTTPError):
            sync_access_rules()
        get.side_effect = requests.ConnectionError("down")
        with self.assertRaises(requests.ConnectionError):
            sync_access_rules()
        get.side_effect = None
        non_json = _response(200)
        non_json.json.side_effect = requests.exceptions.JSONDecodeError("bad json", "", 0)
        get.return_value = non_json
        with self.assertRaises(requests.exceptions.JSONDecodeError):
            sync_access_rules()
        assert stored_version() == "v1"

    @parameterized.expand(
        [
            ("no url", {"SECURITY_HUB_URL": ""}),
            ("purpose disabled", {"SECURITY_HUB_OUTBOUND_JWT_SECRETS": []}),
        ]
    )
    @patch("products.security.backend.logic.sync.requests.get")
    def test_not_configured_does_nothing(self, _name: str, overrides: dict, get: MagicMock) -> None:
        with override_settings(**overrides):
            assert sync_access_rules().status == "not_configured"
        get.assert_not_called()

    @parameterized.expand(
        [
            ("https in production", "https://hub.example.com/", False, False, "updated"),
            ("http localhost under debug", "http://localhost:1234/", True, False, "updated"),
            ("http localhost under test", "http://localhost:1234/", False, True, "updated"),
            ("http in production", "http://hub.example.com/", False, False, "not_configured"),
            ("http localhost outside debug or test", "http://localhost:1234/", False, False, "not_configured"),
        ]
    )
    @patch("products.security.backend.logic.sync.requests.get")
    @patch("products.security.backend.logic.sync.mint_rules_token")
    def test_hub_url_scheme_is_validated(
        self, _name: str, url: str, debug: bool, test_flag: bool, expected: str, mint: MagicMock, get: MagicMock
    ) -> None:
        get.return_value = _response(
            200, {"version": "v1", "region": "us", "rules": [RULE], "generatedAt": GENERATED_AT}
        )
        mint.return_value = "token"
        with override_settings(SECURITY_HUB_URL=url, DEBUG=debug, TEST=test_flag):
            assert sync_access_rules().status == expected
        if expected == "not_configured":
            mint.assert_not_called()
            get.assert_not_called()
