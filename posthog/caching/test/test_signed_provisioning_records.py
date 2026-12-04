from collections.abc import Callable
from typing import Any

from django.test import SimpleTestCase, override_settings

from django_redis.serializers.base import BaseSerializer
from django_redis.serializers.json import JSONSerializer
from parameterized import parameterized

from posthog.caching.plain_data_pickle_serializer import PlainDataPickleSerializer
from posthog.caching.signed_provisioning_records import (
    SIGNATURE_FIELD,
    CheckedRecord,
    ProvisioningRecordSigner,
    ProvisioningRecordType,
    RecordCheck,
    TokenCacheKeys,
    get_signed_record,
    set_signed_record,
)

AUTH_CODE = ProvisioningRecordType.AGENTIC_AUTH_CODE
CACHE_KEY = "provisioning_auth_code:minted-code"
RECORD: dict[str, Any] = {
    "issued_at": "2026-12-04T00:00:00+00:00",
    "user_id": 7,
    "team_id": 3,
    "scopes": ["query:read"],
    "path": None,
    "consent_required": True,
    "code_challenge": "partner-challenge",
}
SIGNED_AT = 1_800_000_000.0
TTL = 300
SIGNER = ProvisioningRecordSigner(keys=("current-key",))


def _signed() -> dict[str, Any]:
    return SIGNER.sign(AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL, now=SIGNED_AT)


def _with_signature(signature: object) -> dict[str, Any]:
    return {**RECORD, SIGNATURE_FIELD: signature}


class _InMemoryCache:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {}

    def get(self, key: str) -> Any:
        return self.values.get(key)

    def set(self, key: str, value: Any, timeout: int) -> None:
        self.values[key] = value


class TestProvisioningRecordSigner(SimpleTestCase):
    @parameterized.expand([("pickle", PlainDataPickleSerializer), ("json", JSONSerializer)])
    def test_signed_record_verifies_after_the_cache_serializer_round_trip(
        self, _name: str, serializer_class: type[BaseSerializer]
    ) -> None:
        serializer = serializer_class({})
        stored = serializer.loads(serializer.dumps(_signed()))

        checked = SIGNER.check(AUTH_CODE, CACHE_KEY, stored, now=SIGNED_AT + TTL)

        assert checked == CheckedRecord(check=RecordCheck.VERIFIED, record=RECORD)

    @parameterized.expand(
        [
            (
                "forged_with_another_key",
                lambda: ProvisioningRecordSigner(keys=("attacker-key",)).sign(
                    AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL, now=SIGNED_AT
                ),
                AUTH_CODE,
                CACHE_KEY,
                RecordCheck.BAD_SIGNATURE,
            ),
            (
                "field_rewritten",
                lambda: {**_signed(), "code_challenge": "attacker-challenge"},
                AUTH_CODE,
                CACHE_KEY,
                RecordCheck.BAD_SIGNATURE,
            ),
            (
                "field_added",
                lambda: {**_signed(), "partner_id": "attacker-partner"},
                AUTH_CODE,
                CACHE_KEY,
                RecordCheck.BAD_SIGNATURE,
            ),
            (
                "expiry_extended",
                lambda: {
                    **_signed(),
                    SIGNATURE_FIELD: f"{int(SIGNED_AT) + 10 * TTL}.{_signed()[SIGNATURE_FIELD].partition('.')[2]}",
                },
                AUTH_CODE,
                CACHE_KEY,
                RecordCheck.BAD_SIGNATURE,
            ),
            (
                "replayed_under_another_cache_key",
                _signed,
                AUTH_CODE,
                "provisioning_auth_code:code-the-attacker-holds",
                RecordCheck.BAD_SIGNATURE,
            ),
            (
                "replayed_as_another_record_type",
                _signed,
                ProvisioningRecordType.AGENTIC_DEEP_LINK,
                CACHE_KEY,
                RecordCheck.BAD_SIGNATURE,
            ),
            ("signature_not_a_string", lambda: _with_signature(123), AUTH_CODE, CACHE_KEY, RecordCheck.MALFORMED),
            ("expiry_not_a_number", lambda: _with_signature("soon.abc"), AUTH_CODE, CACHE_KEY, RecordCheck.MALFORMED),
            ("not_a_dict", lambda: "plain-string", AUTH_CODE, CACHE_KEY, RecordCheck.MALFORMED),
        ]
    )
    def test_refuses_a_record_that_fails_its_signature(
        self,
        _name: str,
        stored: Callable[[], object],
        record_type: ProvisioningRecordType,
        cache_key: str,
        expected: RecordCheck,
    ) -> None:
        checked = SIGNER.check(record_type, cache_key, stored(), now=SIGNED_AT)

        assert checked == CheckedRecord(check=expected, record=None)

    def test_refuses_a_signed_record_after_it_expires(self) -> None:
        checked = SIGNER.check(AUTH_CODE, CACHE_KEY, _signed(), now=SIGNED_AT + TTL + 1)

        assert checked == CheckedRecord(check=RecordCheck.EXPIRED, record=None)

    @parameterized.expand(
        [
            ("old_key_still_verifies", ("old-key",), ("new-key", "old-key"), RecordCheck.VERIFIED),
            ("first_key_signs", ("new-key", "old-key"), ("new-key",), RecordCheck.VERIFIED),
        ]
    )
    def test_key_rotation(
        self, _name: str, signing_keys: tuple[str, ...], verifying_keys: tuple[str, ...], expected: RecordCheck
    ) -> None:
        stored = ProvisioningRecordSigner(keys=signing_keys).sign(
            AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL, now=SIGNED_AT
        )

        checked = ProvisioningRecordSigner(keys=verifying_keys).check(AUTH_CODE, CACHE_KEY, stored, now=SIGNED_AT)

        assert checked.check == expected

    def test_refuses_to_sign_a_record_that_already_has_a_signature_field(self) -> None:
        with self.assertRaises(ValueError):
            SIGNER.sign(AUTH_CODE, CACHE_KEY, _signed(), timeout=TTL, now=SIGNED_AT)


class TestSignedProvisioningRecordCache(SimpleTestCase):
    def setUp(self) -> None:
        self.cache = _InMemoryCache()

    def test_round_trip_returns_the_record_without_its_signature(self) -> None:
        set_signed_record(self.cache, AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL)

        assert SIGNATURE_FIELD in self.cache.values[CACHE_KEY]
        assert get_signed_record(self.cache, AUTH_CODE, CACHE_KEY) == RECORD

    def test_returns_none_for_a_forged_record(self) -> None:
        set_signed_record(self.cache, AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL)
        self.cache.values[CACHE_KEY] = {**self.cache.values[CACHE_KEY], "user_id": 1}

        assert get_signed_record(self.cache, AUTH_CODE, CACHE_KEY) is None

    def test_accepts_an_unsigned_record_from_a_release_without_signing(self) -> None:
        self.cache.set(CACHE_KEY, RECORD, timeout=TTL)

        assert get_signed_record(self.cache, AUTH_CODE, CACHE_KEY) == RECORD

    @override_settings(PROVISIONING_CACHE_SIGNING_KEYS=[])
    def test_without_a_key_writes_unsigned_and_accepts_signed_records_unverified(self) -> None:
        keyed_process_cache_key = "provisioning_auth_code:minted-by-a-keyed-process"
        set_signed_record(self.cache, AUTH_CODE, CACHE_KEY, RECORD, timeout=TTL)
        self.cache.set(
            keyed_process_cache_key,
            SIGNER.sign(AUTH_CODE, keyed_process_cache_key, RECORD, timeout=TTL, now=SIGNED_AT),
            timeout=TTL,
        )

        assert self.cache.values[CACHE_KEY] == RECORD
        assert get_signed_record(self.cache, AUTH_CODE, keyed_process_cache_key) == RECORD


class TestTokenCacheKeys(SimpleTestCase):
    @parameterized.expand(
        [
            ("hashed_prefix_extends_legacy", "provisioning_auth_code:sha256_", "provisioning_auth_code:"),
            ("legacy_prefix_extends_hashed", "provisioning_auth_code:", "provisioning_auth_code:legacy_"),
        ]
    )
    def test_refuses_prefixes_that_let_a_legacy_lookup_reach_a_hashed_key(
        self, _name: str, prefix: str, legacy_prefix: str
    ) -> None:
        with self.assertRaises(ValueError):
            TokenCacheKeys(prefix=prefix, legacy_prefix=legacy_prefix)
