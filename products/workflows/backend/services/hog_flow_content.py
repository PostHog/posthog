from collections.abc import Mapping
from typing import Optional

from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.services.hog_flow_secrets import TemplateCache, strip_content_secrets

DRAFT_CONTENT_FIELDS = (
    "actions",
    "edges",
    "trigger",
    "trigger_masking",
    "conversion",
    "exit_condition",
    "email_sending_rate_limit",
    "abort_action",
    "variables",
)


def deep_merge(target: dict, patch: dict) -> dict:
    """Recursively merge `patch` into `target`. A null leaf deletes the key; a dict merges into a
    dict; anything else replaces. Lets a caller change config.inputs.subject without resending the
    rest of config."""
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            deep_merge(target[key], value)
        else:
            target[key] = value
    return target


def snapshot_content(values: Mapping[str, object], template_cache: Optional[TemplateCache] = None) -> dict:
    """A workflow's content fields in the API shape, without secrets."""
    snapshot = {field: values.get(field) for field in DRAFT_CONTENT_FIELDS}
    for field in ("actions", "edges"):
        if not snapshot[field]:
            snapshot[field] = []
    return strip_content_secrets(snapshot, template_cache=template_cache if template_cache is not None else {})


def snapshot_flow_content(flow: HogFlow, template_cache: Optional[TemplateCache] = None) -> dict:
    return snapshot_content({field: getattr(flow, field) for field in DRAFT_CONTENT_FIELDS}, template_cache)
