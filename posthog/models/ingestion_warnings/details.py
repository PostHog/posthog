import json
from typing import Any

# Ingestion no longer writes `actualValue`, but schema_validation_failed rows written before that
# change still hold the rejected property value. Remove it when the API reads a row, so that the
# response does not show values that property access controls hide. Delete this once no stored
# row has the field.
_REMOVED_ERROR_KEYS = {"schema_validation_failed": frozenset({"actualValue"})}


def load_warning_details(warning_type: str, raw_details: str) -> Any:
    details = json.loads(raw_details)
    removed_keys = _REMOVED_ERROR_KEYS.get(warning_type)
    if removed_keys and isinstance(details, dict) and isinstance(details.get("errors"), list):
        details["errors"] = [
            {key: value for key, value in error.items() if key not in removed_keys}
            if isinstance(error, dict)
            else error
            for error in details["errors"]
        ]
    return details
