import io
import json
import pickle
from typing import Any, NoReturn

from django_redis.serializers.pickle import PickleSerializer

PICKLE_PROTO_MARKER = b"\x80"


class _DenyAllUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> NoReturn:
        raise ValueError(f"cache value must not reference {module}.{name}")


class PickleToJSONSerializer(PickleSerializer):
    """Writes the same pickle as the default cache and reads that pickle or JSON, so pods on the old and the new
    release read each other's values while the write format moves to JSON. Plain data (str, int, float, bool, None,
    list, dict) loads through opcodes that never resolve a class, so refusing every class stops a value planted in
    Redis from running code. JSON is UTF-8 text, which never starts with the pickle protocol marker."""

    def loads(self, value: bytes) -> Any:
        if value.startswith(PICKLE_PROTO_MARKER):
            return _DenyAllUnpickler(io.BytesIO(value)).load()
        return json.loads(value)
