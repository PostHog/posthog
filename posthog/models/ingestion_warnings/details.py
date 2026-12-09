import json
from typing import Any


def load_warning_details(warning_type: str, raw_details: str) -> Any:
    details = json.loads(raw_details)
    # Older schema_validation_failed rows still carry `actualValue`. Delete this once they expire.
    if warning_type == "schema_validation_failed" and isinstance(details, dict):
        for error in details.get("errors") or []:
            if isinstance(error, dict):
                error.pop("actualValue", None)
    return details
