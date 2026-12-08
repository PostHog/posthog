from collections.abc import Mapping
from typing import Any
from urllib.parse import quote


def postgres_url(database: Mapping[str, Any], name: str) -> str:
    """Build a ``postgres://`` URL for database ``name`` from a Django ``DATABASES`` entry.

    The user and password are percent-encoded with ``quote(..., safe="")``. ``quote_plus``
    encodes a space as ``+``, which libpq, sqlx and the Rust services read back as a literal
    plus, so a password with a space fails to authenticate. An empty host or port falls back
    to ``localhost:5432``.
    """
    user = quote(database.get("USER") or "", safe="")
    password = f":{quote(database['PASSWORD'], safe='')}" if database.get("PASSWORD") else ""
    host = database.get("HOST") or "localhost"
    port = database.get("PORT") or "5432"
    return f"postgres://{user}{password}@{host}:{port}/{name}"
