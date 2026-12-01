from copy import deepcopy
from typing import Any, Optional

from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.validation import (
    exposes_secret_dictionary_keys,
    masked_dictionary_secret,
    restore_masked_dictionary_entries,
)

_FUNCTION_TRIGGER_CONFIG_TYPES = frozenset({"webhook", "manual", "tracking_pixel"})


TemplateCache = dict[str, Optional[Any]]


def _function_template_for_action(action: dict, template_cache: Optional[TemplateCache] = None) -> Optional[Any]:
    config = action.get("config") or {}
    action_type = action.get("type", "") or ""
    is_function = "function" in action_type or (
        action_type == "trigger" and config.get("type") in _FUNCTION_TRIGGER_CONFIG_TYPES
    )
    if not is_function:
        return None
    template_id = config.get("template_id", "") or ""
    if template_cache is None:
        return HogFunctionTemplate.get_template(template_id)
    if template_id not in template_cache:
        template_cache[template_id] = HogFunctionTemplate.get_template(template_id)
    return template_cache[template_id]


def secret_keys_for_action(action: dict, template_cache: Optional[TemplateCache] = None) -> set[str]:
    template = _function_template_for_action(action, template_cache)
    if not template:
        return set()
    return {schema["key"] for schema in (template.inputs_schema or []) if schema.get("secret")}


def partition_flow_secrets(
    actions: list[dict], template_cache: Optional[TemplateCache] = None
) -> tuple[list[dict], dict[str, dict]]:
    """Split secret inputs out of each action's config.inputs.

    Returns (stripped_actions, encrypted_map) where encrypted_map is {action_id: {input_key: value}}.
    The input list is not mutated. The map is rebuilt from scratch each call - never merged onto a
    prior map - so secrets for deleted or renamed actions drop out rather than orphaning.
    """
    stripped: list[dict] = []
    encrypted: dict[str, dict] = {}
    for original in actions:
        action = deepcopy(original)
        secret_keys = secret_keys_for_action(action, template_cache)
        if secret_keys:
            inputs = (action.get("config") or {}).get("inputs")
            if isinstance(inputs, dict):
                moved = {key: inputs.pop(key) for key in list(inputs) if key in secret_keys}
                if moved:
                    encrypted[action["id"]] = moved
        stripped.append(action)
    return stripped, encrypted


def plaintext_secret_map(actions: Any, template_cache: Optional[TemplateCache] = None) -> dict[str, dict]:
    if not isinstance(actions, list):
        return {}
    return partition_flow_secrets(actions, template_cache)[1]


def merge_secret_maps(base: Optional[dict], overlay: Optional[dict]) -> dict[str, dict]:
    result: dict[str, dict] = {action_id: dict(values) for action_id, values in (base or {}).items()}
    for action_id, values in (overlay or {}).items():
        result[action_id] = {**result.get(action_id, {}), **values}
    return result


def recover_or_drop_masked_inputs(inputs: Any, secret_keys: set[str], existing: dict) -> None:
    if not isinstance(inputs, dict):
        return
    for key in secret_keys:
        value = inputs.get(key)
        if isinstance(value, dict) and value.get("secret") and "value" not in value:
            stored = existing.get(key)
            if stored:
                inputs[key] = stored
            else:
                inputs.pop(key, None)
        elif isinstance(value, dict):
            restored, missing = restore_masked_dictionary_entries(value, existing.get(key))
            if isinstance(restored.get("value"), dict):
                for entry in missing:
                    restored["value"].pop(entry, None)
            inputs[key] = restored


def mask_secret_action_inputs(
    actions: list[dict], secrets_by_action: dict[str, dict], template_cache: Optional[TemplateCache] = None
) -> list[dict]:
    for flow_action in actions:
        template = _function_template_for_action(flow_action, template_cache)
        schemas = (template.inputs_schema or []) if template else []
        secret_keys = {schema["key"] for schema in schemas if schema.get("secret")}
        if not secret_keys:
            continue
        inputs = (flow_action.get("config") or {}).get("inputs")
        if not isinstance(inputs, dict):
            continue
        action_id = flow_action.get("id")
        action_secrets = secrets_by_action.get(action_id, {}) if isinstance(action_id, str) else {}
        for key in secret_keys:
            stored = action_secrets.get(key) or inputs.get(key)
            if not stored:
                continue
            schema = next(s for s in schemas if s.get("key") == key)
            inputs[key] = (
                masked_dictionary_secret(stored)
                if exposes_secret_dictionary_keys(schema, schemas)
                else {"secret": True}
            )
    return actions


def mask_derived_trigger(content: dict, template_cache: Optional[TemplateCache] = None) -> None:
    actions = content.get("actions")
    if "trigger" not in content or not isinstance(actions, list):
        return
    trigger_action = next(
        (a for a in actions if isinstance(a, dict) and a.get("type") == "trigger"),
        None,
    )
    if trigger_action is not None:
        content["trigger"] = trigger_action.get("config")


def mask_trigger_config(
    actions: Any, trigger: Any, secrets_by_action: dict[str, dict], template_cache: Optional[TemplateCache] = None
) -> Any:
    trigger_action = next(
        (a for a in (actions or []) if isinstance(a, dict) and a.get("type") == "trigger"),
        None,
    )
    trigger_action = (
        deepcopy(trigger_action)
        if trigger_action is not None
        else {"type": "trigger", "config": deepcopy(trigger) if trigger else {}}
    )
    masked = mask_secret_action_inputs([trigger_action], secrets_by_action, template_cache)
    return masked[0].get("config")


def mask_workflow_fields(
    fields: dict[str, Any],
    *,
    live_actions: Any,
    live_trigger: Any,
    encrypted_inputs: Optional[dict],
    draft_encrypted_inputs: Optional[dict],
    template_cache: TemplateCache,
    mask_trigger: bool = True,
) -> None:
    """Replace each set secret input in the `actions`, `trigger` and `draft` entries of `fields` with
    the {"secret": True} presence marker. Rewrites the entries of `fields`, never the values they
    point to, so the stored workflow stays unchanged."""
    live_secrets = encrypted_inputs or {}
    if isinstance(fields.get("actions"), list):
        fields["actions"] = mask_secret_action_inputs(deepcopy(fields["actions"]), live_secrets, template_cache)
    if mask_trigger and "trigger" in fields:
        fields["trigger"] = mask_trigger_config(live_actions, live_trigger, live_secrets, template_cache)
    draft = fields.get("draft")
    if isinstance(draft, dict) and isinstance(draft.get("actions"), list):
        draft = deepcopy(draft)
        draft["actions"] = mask_secret_action_inputs(
            draft["actions"], merge_secret_maps(live_secrets, draft_encrypted_inputs), template_cache
        )
        mask_derived_trigger(draft, template_cache)
        fields["draft"] = draft


def strip_secrets_from_content(content: dict, template_cache: Optional[TemplateCache] = None) -> dict[str, dict]:
    actions = content.get("actions")
    if not isinstance(actions, list):
        return {}
    stripped, encrypted = partition_flow_secrets(actions, template_cache)
    content["actions"] = stripped
    if "trigger" in content:
        trigger_action = next((action for action in stripped if action.get("type") == "trigger"), None)
        if trigger_action is not None:
            content["trigger"] = trigger_action.get("config")
    return encrypted


def strip_content_secrets(content: dict, template_cache: Optional[TemplateCache] = None) -> dict:
    normalized = dict(content)
    strip_secrets_from_content(normalized, template_cache)
    return normalized


def rehydrate_flow_secrets(actions: list[dict], secrets_by_action: dict[str, dict]) -> list[dict]:
    result: list[dict] = []
    for original in actions:
        action = deepcopy(original)
        action_id = action.get("id")
        action_secrets = secrets_by_action.get(action_id) if isinstance(action_id, str) else None
        config = action.get("config")
        if action_secrets and isinstance(config, dict) and isinstance(config.get("inputs"), dict):
            config["inputs"] = {**config["inputs"], **action_secrets}
        result.append(action)
    return result
