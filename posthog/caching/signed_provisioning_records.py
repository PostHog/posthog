import json
import math
import time
import hashlib
from enum import StrEnum
from typing import Any, Protocol

from django.conf import settings
from django.utils.crypto import constant_time_compare, salted_hmac

import structlog
from prometheus_client import Counter

from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception

logger = structlog.get_logger(__name__)

SIGNATURE_FIELD = "_signature"
_HMAC_KEY_SALT = "posthog.caching.signed_provisioning_records"


class ProvisioningRecordType(StrEnum):
    AGENTIC_AUTH_CODE = "agentic_auth_code"
    AGENTIC_PENDING_CONSENT = "agentic_pending_consent"
    AGENTIC_DEEP_LINK = "agentic_deep_link"
    STRIPE_AUTH_CODE = "stripe_auth_code"
    STRIPE_DEEP_LINK = "stripe_deep_link"


class RecordCheck(StrEnum):
    VERIFIED = "verified"
    UNSIGNED = "unsigned"
    UNVERIFIABLE = "unverifiable"
    MALFORMED = "malformed"
    BAD_SIGNATURE = "bad_signature"
    EXPIRED = "expired"


# A release without signing, and a process with no signing key, write unsigned records. A deploy keeps both kinds
# of process running for a while, so refusing their records would fail auth codes that partners are redeeming.
ACCEPTED_CHECKS = frozenset({RecordCheck.VERIFIED, RecordCheck.UNSIGNED, RecordCheck.UNVERIFIABLE})

READS_COUNTER = Counter(
    "posthog_provisioning_cache_record_reads_total",
    "Provisioning cache records read, by record type and signature check. A malformed, bad_signature or expired "
    "check means the record was refused.",
    labelnames=["record_type", "check"],
)
LEGACY_KEY_READS_COUNTER = Counter(
    "posthog_provisioning_cache_legacy_key_reads_total",
    "Provisioning cache records found under a key that holds the raw token rather than its hash.",
    labelnames=["record_type"],
)
UNSIGNED_WRITES_COUNTER = Counter(
    "posthog_provisioning_cache_unsigned_record_writes_total",
    "Provisioning cache records written without a signature because PROVISIONING_CACHE_SIGNING_KEYS is empty.",
    labelnames=["record_type"],
)


class RefusedProvisioningRecord(Exception):
    pass


class ProvisioningCache(Protocol):
    def get(self, key: str) -> object: ...

    def set(self, key: str, value: object, timeout: int) -> object: ...


# Anything that can scan the cache can read key names, so a record is stored under a hash of the token that redeems it.
@frozen
class TokenCacheKeys:
    prefix: str
    legacy_prefix: str

    def __post_init__(self) -> None:
        # A legacy lookup appends a caller-supplied token to legacy_prefix. If one prefix starts with the other, a
        # caller who reads a hashed key name can spell that key as a legacy lookup and redeem the record.
        if self.prefix.startswith(self.legacy_prefix) or self.legacy_prefix.startswith(self.prefix):
            raise ValueError("The hashed and legacy key prefixes must not start with each other")

    def for_token(self, token: str) -> str:
        return f"{self.prefix}{hashlib.sha256(token.encode()).hexdigest()}"

    def legacy_key(self, token: str) -> str:
        return f"{self.legacy_prefix}{token}"

    def lookups(self, token: str) -> tuple[str, ...]:
        return (self.for_token(token), self.legacy_key(token))


def _mac(key: str, record_type: ProvisioningRecordType, cache_key: str, expires_at: int, record: dict[str, Any]) -> str:
    message = json.dumps([record_type.value, cache_key, expires_at, record], sort_keys=True, separators=(",", ":"))
    return salted_hmac(_HMAC_KEY_SALT, message, secret=key, algorithm="sha256").hexdigest()


@frozen
class CheckedRecord:
    check: RecordCheck
    record: dict[str, Any] | None


@frozen
class ProvisioningRecordSigner:
    keys: tuple[str, ...]

    def sign(
        self,
        record_type: ProvisioningRecordType,
        cache_key: str,
        record: dict[str, Any],
        *,
        timeout: int,
        now: float,
    ) -> dict[str, Any]:
        if SIGNATURE_FIELD in record:
            raise ValueError(f"A provisioning record must not contain the {SIGNATURE_FIELD} field")
        if not self.keys:
            return record
        expires_at = math.ceil(now) + timeout
        mac = _mac(self.keys[0], record_type, cache_key, expires_at, record)
        # The signature is a field next to the record's own fields, so a release that reads the record without
        # checking it still finds every field where it expects one.
        return {**record, SIGNATURE_FIELD: f"{expires_at}.{mac}"}

    def check(
        self, record_type: ProvisioningRecordType, cache_key: str, stored: object, *, now: float
    ) -> CheckedRecord:
        if not isinstance(stored, dict):
            return CheckedRecord(check=RecordCheck.MALFORMED, record=None)
        if SIGNATURE_FIELD not in stored:
            return CheckedRecord(check=RecordCheck.UNSIGNED, record=stored)

        record = {field: value for field, value in stored.items() if field != SIGNATURE_FIELD}
        signature = stored[SIGNATURE_FIELD]
        if not isinstance(signature, str):
            return CheckedRecord(check=RecordCheck.MALFORMED, record=None)
        expires_text, _, mac = signature.partition(".")
        try:
            expires_at = int(expires_text)
            expected_macs = [_mac(key, record_type, cache_key, expires_at, record) for key in self.keys]
        except (TypeError, ValueError):
            return CheckedRecord(check=RecordCheck.MALFORMED, record=None)

        if not self.keys:
            return CheckedRecord(check=RecordCheck.UNVERIFIABLE, record=record)
        if not any(constant_time_compare(mac, expected) for expected in expected_macs):
            return CheckedRecord(check=RecordCheck.BAD_SIGNATURE, record=None)
        # The cache expires the key on its own. This check stops a copy of a signed record from coming back after
        # the code was redeemed and the key expired.
        if expires_at < now:
            return CheckedRecord(check=RecordCheck.EXPIRED, record=None)
        return CheckedRecord(check=RecordCheck.VERIFIED, record=record)


def _signer() -> ProvisioningRecordSigner:
    return ProvisioningRecordSigner(keys=tuple(settings.PROVISIONING_CACHE_SIGNING_KEYS))


def set_signed_record(
    cache: ProvisioningCache,
    record_type: ProvisioningRecordType,
    cache_key: str,
    record: dict[str, Any],
    *,
    timeout: int,
) -> None:
    signer = _signer()
    if not signer.keys:
        UNSIGNED_WRITES_COUNTER.labels(record_type=record_type.value).inc()
        logger.warning("provisioning_cache.unsigned_record_write", record_type=record_type.value)
    cache.set(cache_key, signer.sign(record_type, cache_key, record, timeout=timeout, now=time.time()), timeout=timeout)


def get_signed_record(
    cache: ProvisioningCache, record_type: ProvisioningRecordType, cache_key: str
) -> dict[str, Any] | None:
    stored = cache.get(cache_key)
    if stored is None:
        return None
    checked = _signer().check(record_type, cache_key, stored, now=time.time())
    READS_COUNTER.labels(record_type=record_type.value, check=checked.check.value).inc()
    if checked.check in ACCEPTED_CHECKS:
        return checked.record
    # The cache key holds the secret token that redeems the record, so it stays out of the report.
    capture_exception(
        RefusedProvisioningRecord(f"Refused a {record_type.value} record: {checked.check.value}"),
        {"record_type": record_type.value, "check": checked.check.value},
    )
    return None


@frozen
class StoredRecord:
    cache_key: str
    record: dict[str, Any]


def get_token_record(
    cache: ProvisioningCache, record_type: ProvisioningRecordType, keys: TokenCacheKeys, token: str
) -> StoredRecord | None:
    hashed_key = keys.for_token(token)
    record = get_signed_record(cache, record_type, hashed_key)
    if record is not None:
        return StoredRecord(cache_key=hashed_key, record=record)
    legacy_key = keys.legacy_key(token)
    record = get_signed_record(cache, record_type, legacy_key)
    if record is None:
        return None
    LEGACY_KEY_READS_COUNTER.labels(record_type=record_type.value).inc()
    return StoredRecord(cache_key=legacy_key, record=record)
