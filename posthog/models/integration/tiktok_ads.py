from typing import Any

# The largest integer that an IEEE double holds exactly. JSON readers that parse numbers as
# doubles (JavaScript, the credentials service) round anything beyond it.
MAX_SAFE_JSON_INTEGER = 2**53 - 1

# Config keys that hold lists of TikTok ids. Every id in them is a string, also a small one.
ID_LIST_CONFIG_KEYS = ("advertiser_ids",)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def unsafe_ints_as_strings(value: Any) -> Any:
    """Return `value` with each integer beyond ±MAX_SAFE_JSON_INTEGER as a string, also in nested lists and dicts."""
    if _is_int(value) and abs(value) > MAX_SAFE_JSON_INTEGER:
        return str(value)
    if isinstance(value, list):
        return [unsafe_ints_as_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: unsafe_ints_as_strings(item) for key, item in value.items()}
    return value


def config_with_string_ids(config: dict[str, Any]) -> dict[str, Any]:
    """The `tiktok-ads` config to store: TikTok ids are strings, because they are identifiers, not numbers."""
    result = unsafe_ints_as_strings(config)
    for key in ID_LIST_CONFIG_KEYS:
        ids = result.get(key)
        if isinstance(ids, list):
            result[key] = [str(item) if _is_int(item) else item for item in ids]
    return result
