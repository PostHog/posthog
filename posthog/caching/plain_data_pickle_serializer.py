import io
import pickle
from typing import Any, NoReturn

from django_redis.serializers.pickle import PickleSerializer


class _DenyAllUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> NoReturn:
        raise ValueError(f"cache value must not reference {module}.{name}")


class PlainDataPickleSerializer(PickleSerializer):
    """Writes the same pickle as the default cache, so pods on the old and the new release read each other's
    values during a deploy. Plain data (str, int, float, bool, None, list, dict) loads through opcodes that
    never resolve a class, so refusing every class stops a value planted in Redis from running code."""

    def loads(self, value: bytes) -> Any:
        return _DenyAllUnpickler(io.BytesIO(value)).load()
