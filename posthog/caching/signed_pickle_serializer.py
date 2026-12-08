import io
import hmac
import hashlib
import threading
from typing import Any

from django.conf import settings

import structlog
from django_redis.serializers.pickle import PickleSerializer
from prometheus_client import Counter, Gauge

from posthog.caching.plain_data_pickle_serializer import CacheValueRefusedError, PlainDataUnpickler
from posthog.dataclasses import frozen

logger = structlog.get_logger(__name__)

SIGNATURE_DOMAIN = b"posthog:django-cache-value:v1\x00"
# Unsigned pickles end in STOP ("."), so choose a different suffix.
SIGNATURE_SUFFIX = b"\x00phsig1"
TAG_LENGTH = hashlib.sha256().digest_size

# Rust's serde-pickle rejects trailing bytes, so scalar encodings must stay unchanged.
UNSIGNED_TYPES = (str, bytes, int, float, bool, type(None))

CACHE_VALUE_SIGNATURE_COUNTER = Counter(
    "posthog_redis_cache_value_signature_counter",
    "Cache reads that did not carry a valid signature, by outcome. Signed reads and plain data are not counted.",
    labelnames=["outcome"],
)

CACHE_VALUE_SIGNING_STATE_GAUGE = Gauge(
    "posthog_redis_cache_value_signing_state",
    "Set to 1 for the cache value signing state of each process.",
    labelnames=["keys", "require_signed_objects"],
    multiprocess_mode="livemax",
)


class SigningStateReport:
    def __init__(self) -> None:
        self._reported = False
        self._lock = threading.Lock()

    def report_once(self, has_keys: bool, require_signed_objects: bool) -> None:
        with self._lock:
            if self._reported:
                return
            self._reported = True
        CACHE_VALUE_SIGNING_STATE_GAUGE.labels(
            keys="configured" if has_keys else "missing",
            require_signed_objects="on" if require_signed_objects else "off",
        ).set(1)
        if settings.CLOUD_DEPLOYMENT and not has_keys:
            logger.warning("cache_signing_keys_missing")


SIGNING_STATE_REPORT = SigningStateReport()


class UnsignedClassNameLog:
    max_names = 200

    def __init__(self) -> None:
        self._names: set[str] = set()
        self._lock = threading.Lock()

    def warn_once(self, class_name: str) -> None:
        with self._lock:
            if class_name in self._names or len(self._names) >= self.max_names:
                return
            self._names.add(class_name)
        logger.warning("unsigned_cache_value_with_class_loaded", class_name=class_name)


UNSIGNED_CLASS_NAME_LOG = UnsignedClassNameLog()


@frozen
class KeyBoundValue:
    """Preserve the Redis key through django-redis's value-only dumps call."""

    value: Any
    context: bytes


class SignedPickleSerializer(PickleSerializer):
    """Append an HMAC tag after STOP so older releases can still read signed values."""

    def __init__(self, options: dict[str, Any]) -> None:
        super().__init__(options)
        self._keys = [key.encode() for key in settings.CACHE_SIGNING_KEYS]
        self._require_signed_objects: bool = settings.CACHE_REQUIRE_SIGNED_OBJECTS
        SIGNING_STATE_REPORT.report_once(bool(self._keys), self._require_signed_objects)

    def _tag(self, key: bytes, context: bytes, body: bytes) -> bytes:
        # Delimit the variable-length key from the pickle body.
        message = SIGNATURE_DOMAIN + len(context).to_bytes(4, "big") + context + body
        return hmac.digest(key, message, "sha256")

    def _verified_body(self, value: bytes, context: bytes) -> bytes | None:
        if not value.endswith(SIGNATURE_SUFFIX):
            return None
        tag_end = len(value) - len(SIGNATURE_SUFFIX)
        body_end = tag_end - TAG_LENGTH
        if body_end > 0:
            body = value[:body_end]
            tag = value[body_end:tag_end]
            for key in self._keys:
                if hmac.compare_digest(tag, self._tag(key, context, body)):
                    return body
        CACHE_VALUE_SIGNATURE_COUNTER.labels(outcome="bad_signature").inc()
        return None

    def _load_unsigned(self, value: bytes) -> Any:
        try:
            return PlainDataUnpickler(io.BytesIO(value)).load()
        except CacheValueRefusedError as refused:
            if self._require_signed_objects:
                CACHE_VALUE_SIGNATURE_COUNTER.labels(outcome="unsigned_object_refused").inc()
                raise
            CACHE_VALUE_SIGNATURE_COUNTER.labels(outcome="unsigned_object_loaded").inc()
            UNSIGNED_CLASS_NAME_LOG.warn_once(refused.class_name)
        return super().loads(value)

    def dumps_for_key(self, value: Any, context: bytes) -> bytes:
        body = super().dumps(value)
        if not self._keys or type(value) in UNSIGNED_TYPES:
            return body
        return body + self._tag(self._keys[0], context, body) + SIGNATURE_SUFFIX

    def loads_for_key(self, value: bytes, context: bytes) -> Any:
        if not self._keys:
            return super().loads(value)
        body = self._verified_body(value, context)
        if body is None:
            return self._load_unsigned(value)
        return super().loads(body)

    def dumps(self, value: Any) -> bytes:
        if isinstance(value, KeyBoundValue):
            return self.dumps_for_key(value.value, value.context)
        return self.dumps_for_key(value, b"")

    def loads(self, value: bytes) -> Any:
        return self.loads_for_key(value, b"")
