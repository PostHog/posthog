"""The saves that must carry a function's stored secret inputs typed again.

A secret input is typed into one function, and the code reads its value. A change to the code, the inputs or the
mappings could send it anywhere, so such a change must carry every stored secret typed again. The stored secret then
only ever runs with code that someone who knows it saved.
"""

import re
import json
from enum import StrEnum
from typing import Any, Optional


class SecretReentry(StrEnum):
    REENTERED = "reentered"
    REFUSED = "refused"
    WOULD_REFUSE = "would_refuse"
    STAGED = "staged"


def stored_secrets(inputs: Optional[dict], inputs_schema: Optional[list], encrypted_inputs: Optional[dict]) -> dict:
    """Every secret the worker resolves for a stored function. A secret saved before inputs were encrypted is still
    in plaintext `inputs`, and the worker merges both columns by name."""
    plaintext = inputs if isinstance(inputs, dict) else {}
    secret_keys = {
        schema.get("key") for schema in inputs_schema or [] if isinstance(schema, dict) and schema.get("secret")
    }
    return {
        **{key: entry for key, entry in plaintext.items() if key in secret_keys and isinstance(entry, dict)},
        **{key: entry for key, entry in (encrypted_inputs or {}).items() if isinstance(entry, dict)},
    }


def mapping_secret_values(mappings: Any) -> dict[str, set[str]]:
    """Secrets saved in plaintext mapping inputs before mappings refused secret inputs, as the JSON values stored under
    each key. The worker lays each mapping's inputs over the function's, so the code reads them by name."""
    values: dict[str, set[str]] = {}
    for mapping in mappings or []:
        if not isinstance(mapping, dict) or not isinstance(mapping.get("inputs"), dict):
            continue
        for schema in mapping.get("inputs_schema") or []:
            if isinstance(schema, dict) and schema.get("secret"):
                key = str(schema.get("key"))
                entry = mapping["inputs"].get(key)
                if isinstance(entry, dict) and entry.get("value") not in (None, "", {}):
                    values.setdefault(key, set()).add(json.dumps(entry["value"], default=str, sort_keys=True))
    return values


def carried_mapping_secrets(stored: dict[str, set[str]], mappings: Any) -> set[str]:
    return {
        key
        for mapping in mappings or []
        if isinstance(mapping, dict) and isinstance(mapping.get("inputs"), dict)
        for key, entry in mapping["inputs"].items()
        if isinstance(entry, dict)
        and json.dumps(entry.get("value"), default=str, sort_keys=True) in stored.get(str(key), set())
    }


def filled_secret_keys(secrets: dict) -> set[str]:
    # A blank optional secret holds nothing the code could send.
    return {key for key, entry in secrets.items() if entry.get("value") not in (None, "", {})}


_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]*")


def _is_array_index(key: str) -> bool:
    # Python refuses to convert a string of thousands of digits, and an array index has at most ten.
    return len(key) <= 10 and bool(_ARRAY_INDEX.fullmatch(key)) and int(key) < 2**32 - 1


def worker_key_order(value: Any) -> Optional[list[str]]:
    """The order the worker reads a dictionary's entries in, such as through `values()`. An encrypted secret keeps
    the order it was written in, and JavaScript lists array-index keys first, ascending, then the rest as written."""
    if not isinstance(value, dict):
        return None
    keys = [str(key) for key in value]
    return sorted(filter(_is_array_index, keys), key=int) + [key for key in keys if not _is_array_index(key)]


def in_worker_order(value: Any) -> Any:
    """A value whose JSON keeps the order the worker reads every nested dictionary in, even with sorted keys.
    Each dictionary and list is tagged, so the two cannot encode alike."""
    if isinstance(value, dict):
        entries = {str(key): entry for key, entry in value.items()}
        return ["dict", [[key, in_worker_order(entries[key])] for key in worker_key_order(entries) or []]]
    if isinstance(value, list):
        return ["list", [in_worker_order(entry) for entry in value]]
    return value


def replaces_stored_value(value: Any, stored: Any) -> bool:
    """Whether a staged value keeps none of the stored one. A dictionary edited with some entries still masked
    keeps those entries, so it does not."""
    if value == stored:
        return False
    if isinstance(value, dict) and isinstance(stored, dict):
        return not any(key in stored and stored[key] == entry for key, entry in value.items())
    return True


# Fields the serializer computes from what the user saved. Each sits at a fixed place, never inside a value, so a
# value that holds a key with one of these names still counts.
_DERIVED_FIELDS = frozenset({"bytecode", "bytecode_contract", "bytecode_error", "input_deps", "order", "transpiled"})


def _without_derived_fields(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    return {key: value for key, value in entry.items() if key not in _DERIVED_FIELDS}


def _authored_input(item: Any, secret: bool) -> Any:
    authored = _without_derived_fields(item)
    if not isinstance(authored, dict):
        return authored
    # The worker evaluates an input without templating as Hog.
    authored["templating"] = authored.get("templating") or "hog"
    if secret:
        # A secret's value is compared apart, but how the worker evaluates it, such as its templating, counts.
        authored.pop("value", None)
    return authored


def _authored_inputs(inputs: Any, secret_keys: set[str]) -> Any:
    if not isinstance(inputs, dict):
        return inputs
    return {str(key): _authored_input(item, key in secret_keys) for key, item in inputs.items()}


def _authored_mapping(mapping: Any) -> Any:
    if not isinstance(mapping, dict):
        return mapping
    return {
        **mapping,
        "inputs": _authored_inputs(mapping.get("inputs"), set()),
        "filters": _without_derived_fields(mapping.get("filters")),
    }


def guarded_content(hog: Optional[str], inputs: Any, inputs_schema: Any, mappings: Any, secret_keys: set[str]) -> str:
    """Everything the user saved that decides where the code sends a secret it reads, as canonical JSON. Any change
    to it counts, so no field can be missed. Derived values such as bytecode are left out, because the editor sends
    the whole config on every save and a recompile must not count as a change. Secret values are compared apart."""
    return json.dumps(
        {
            # The serializer trims the code it saves.
            "hog": (hog or "").strip(),
            "inputs_schema": inputs_schema or [],
            "inputs": _authored_inputs(inputs, secret_keys),
            "mappings": [_authored_mapping(mapping) for mapping in mappings or []],
        },
        default=str,
        sort_keys=True,
    )
