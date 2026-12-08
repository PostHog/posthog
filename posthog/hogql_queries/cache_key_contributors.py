from collections.abc import Callable

_CONTRIBUTORS: dict[str, Callable[[int], str | None]] = {}


def register_cache_key_contributor(key: str, fn: Callable[[int], str | None]) -> None:
    _CONTRIBUTORS[key] = fn


def registered_cache_key_contributors() -> dict[str, Callable[[int], str | None]]:
    return _CONTRIBUTORS
