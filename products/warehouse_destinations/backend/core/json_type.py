import re
from typing import Literal, Self

import orjson
import pyarrow as pa


class JsonScalar(pa.ExtensionScalar):
    def as_py(self, *, maps_as_pydicts: Literal["lossy", "strict"] | None = None) -> object:
        if not self.value:
            return None

        value = self.value.as_py()
        if not value:
            return None

        json_bytes = value.encode("utf-8", "replace")
        try:
            return orjson.loads(json_bytes)
        except orjson.JSONDecodeError:
            pass

        if re.search(r"[\t\n\r\f\v]", value):
            value = value.encode("unicode-escape").decode("utf-8")
            json_bytes = value.encode("utf-8", "replace")
            try:
                return orjson.loads(json_bytes)
            except orjson.JSONDecodeError:
                pass

        json_bytes = json_bytes.decode("raw-unicode-escape").encode("utf-8", "replace")
        try:
            return orjson.loads(json_bytes)
        except orjson.JSONDecodeError:
            pass

        if not value.startswith("{") and not value.endswith("}"):
            value = f'"{value}"'
        return orjson.loads(value.encode("utf-8", "replace").decode("raw-unicode-escape").encode("utf-8", "replace"))


class JsonType(pa.ExtensionType):
    def __init__(self) -> None:
        super().__init__(pa.string(), "json")

    def __arrow_ext_serialize__(self) -> bytes:
        return b""

    def __hash__(self) -> int:
        return pa.DataType.__hash__(self)

    @classmethod
    def __arrow_ext_deserialize__(cls, storage_type: pa.DataType, serialized: bytes) -> Self:
        return cls()

    def __arrow_ext_scalar_class__(self) -> type[JsonScalar]:
        return JsonScalar
