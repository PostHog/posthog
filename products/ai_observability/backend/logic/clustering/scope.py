import json
import hashlib

FOCUSED_SCOPE_PREFIX = "focus-"


def scope_key(analysis_level: str, event_filters: list[dict], focus: str = "") -> str:
    scope = [analysis_level, event_filters, focus] if focus else [analysis_level, event_filters]
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:32]
    return FOCUSED_SCOPE_PREFIX + digest if focus else digest
