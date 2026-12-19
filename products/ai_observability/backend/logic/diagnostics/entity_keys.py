import re
import hashlib
from collections.abc import Sequence
from typing import Final

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr

ENTITY_KEY_LENGTH: Final = 16
_ENTITY_KEY = re.compile(f"[0-9a-f]{{{ENTITY_KEY_LENGTH}}}")


class MalformedEntityKeyError(ValueError):
    pass


def entity_key(text: str) -> str:
    """The key a list hands out for an error message or a tool name. It is a hash, so a URL, a log line or a page that
    holds the key never holds the text, and `keyed_in` matches the text by it in ClickHouse."""
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()[:ENTITY_KEY_LENGTH]


def checked_entity_key(key: str) -> str:
    if not _ENTITY_KEY.fullmatch(key):
        raise MalformedEntityKeyError(key)
    return key


def keyed_in(text: ast.Expr, keys: Sequence[str]) -> ast.Expr:
    """Whether the text's `entity_key` is one of `keys`, computed the same way in ClickHouse."""
    return parse_expr(
        "substring(lower(hex(MD5({text}))), 1, {length}) IN {keys}",
        placeholders={
            "text": text,
            "length": ast.Constant(value=ENTITY_KEY_LENGTH),
            "keys": ast.Constant(value=list(keys)),
        },
    )
