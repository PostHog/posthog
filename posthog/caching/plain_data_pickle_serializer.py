import io
import pickle
from typing import Any, NoReturn

from django_redis.serializers.pickle import PickleSerializer


class CacheValueRefusedError(ValueError):
    """The cache value references a class, and the reader only accepts plain data for it."""

    def __init__(self, class_name: str) -> None:
        # Callers log this message, so keep the class name separate.
        super().__init__("cache value must not reference any class")
        self.class_name = class_name


class PlainDataUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> NoReturn:
        raise CacheValueRefusedError(f"{module}.{name}")


class PlainDataPickleSerializer(PickleSerializer):
    """Writes the same pickle as the default cache, so pods on the old and the new release read each other's
    values during a deploy. Plain data (str, int, float, bool, None, list, dict) loads through opcodes that
    never resolve a class, so refusing every class stops a value planted in Redis from running code."""

    def loads(self, value: bytes) -> Any:
        return PlainDataUnpickler(io.BytesIO(value)).load()
