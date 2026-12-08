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


class RestrictedUnpickleRefused(ValueError):
    def __init__(self, class_path: str) -> None:
        super().__init__("cache value references a class outside the allowlist")
        self.class_path = class_path


class _AllowlistUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        if (module, name) not in RESTRICTED_UNPICKLE_ALLOWED_CLASSES:
            raise RestrictedUnpickleRefused(f"{module}.{name}")
        return super().find_class(module, name)


class PlainDataPickleSerializer(PickleSerializer):
    """Writes the same pickle as the default cache, so pods on the old and the new release read each other's
    values during a deploy. Plain data (str, int, float, bool, None, list, dict) loads through opcodes that
    never resolve a class, so refusing every class stops a value planted in Redis from running code."""

    def loads(self, value: bytes) -> Any:
        return _DenyAllUnpickler(io.BytesIO(value)).load()


class RestrictedPickleShadowSerializer(PickleSerializer):
    """Loads every value as the default serializer does, and counts each value the allowlist unpickler would
    refuse, by the first class it refused. When the count stays at zero, the default cache can enforce the
    allowlist without breaking a read."""

    def loads(self, value: bytes) -> Any:
        try:
            return _AllowlistUnpickler(io.BytesIO(value)).load()
        except RestrictedUnpickleRefused as refused:
            DEFAULT_CACHE_UNPICKLE_REFUSED_COUNTER.labels(class_path=refused.class_path).inc()
        return super().loads(value)
