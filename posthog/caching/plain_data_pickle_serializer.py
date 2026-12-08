import io
import pickle
from typing import Any, NoReturn

from django_redis.serializers.pickle import PickleSerializer
from prometheus_client import Counter

DEFAULT_CACHE_UNPICKLE_REFUSED_COUNTER = Counter(
    "posthog_default_cache_unpickle_refused_total",
    "Cache reads the restricted unpickler refused and the shadow serializer loaded with full pickle",
    labelnames=["class_path"],
)

# Value types whose constructors take plain data and cannot reach other code. `builtins.getattr` stays out even
# though a ZoneInfo datetime needs it, because it can fetch any attribute of a class it is given.
RESTRICTED_UNPICKLE_ALLOWED_CLASSES: frozenset[tuple[str, str]] = frozenset(
    {
        ("collections", "OrderedDict"),
        ("datetime", "date"),
        ("datetime", "datetime"),
        ("datetime", "time"),
        ("datetime", "timedelta"),
        ("datetime", "timezone"),
        ("decimal", "Decimal"),
        ("uuid", "SafeUUID"),
        ("uuid", "UUID"),
    }
)


class _DenyAllUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> NoReturn:
        raise ValueError("cache value must not reference any class")


class _ShadowAllowlistUnpickler(pickle.Unpickler):
    first_refused_class_path: str | None = None

    def find_class(self, module: str, name: str) -> Any:
        found = super().find_class(module, name)
        # Recorded only after the class resolves, so a planted value cannot mint metric labels for names that
        # do not exist.
        if self.first_refused_class_path is None and (module, name) not in RESTRICTED_UNPICKLE_ALLOWED_CLASSES:
            self.first_refused_class_path = f"{module}.{name}"
        return found


class PlainDataPickleSerializer(PickleSerializer):
    """Writes the same pickle as the default cache, so pods on the old and the new release read each other's
    values during a deploy. Plain data (str, int, float, bool, None, list, dict) loads through opcodes that
    never resolve a class, so refusing every class stops a value planted in Redis from running code."""

    def loads(self, value: bytes) -> Any:
        return _DenyAllUnpickler(io.BytesIO(value)).load()


class RestrictedPickleShadowSerializer(PickleSerializer):
    """Loads every value as the default serializer does, in a single pass, and counts each value the allowlist
    unpickler would refuse, by the first class it would refuse. When the count stays at zero, the default cache
    can enforce the allowlist without breaking a read."""

    def loads(self, value: bytes) -> Any:
        unpickler = _ShadowAllowlistUnpickler(io.BytesIO(value))
        loaded = unpickler.load()
        if unpickler.first_refused_class_path is not None:
            DEFAULT_CACHE_UNPICKLE_REFUSED_COUNTER.labels(class_path=unpickler.first_refused_class_path).inc()
        return loaded
