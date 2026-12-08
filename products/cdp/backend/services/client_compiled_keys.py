from typing import Literal

import structlog
from prometheus_client import Counter
from pydantic import JsonValue

logger = structlog.get_logger(__name__)

COMPILED_KEYS = frozenset(
    {"bytecode", "bytecode_sig", "transpiled", "bytecode_contract", "bytecode_error", "input_deps"}
)

# The server compiles these keys and drops them from the request. The hog function test panel sends back the compiled
# code it loaded for filters and the function's own code, but not for inputs, so only keys on an input are counted.
# Two app paths can still send input code back and count here: the survey notification test, and a workflow test
# while a step's template is not loaded.
TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS = Counter(
    "cdp_test_invocations_with_client_compiled_keys_total",
    "Test invocations whose request body had compiled keys (bytecode, transpiled) on an input before the server "
    "removed them",
    labelnames=["route", "auth"],
)


def _input_stores(configuration: object, route: str) -> list[object]:
    if not isinstance(configuration, dict):
        return []
    if route == "hog_function":
        mappings = configuration.get("mappings")
        steps = mappings if isinstance(mappings, list) else []
        return [configuration.get("inputs"), *(step.get("inputs") for step in steps if isinstance(step, dict))]
    actions = configuration.get("actions")
    steps = actions if isinstance(actions, list) else []
    return [
        step["config"].get("inputs")
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("config"), dict)
    ]


def _compiled_input_keys(configuration: object, route: str) -> set[str]:
    found: set[str] = set()
    for store in _input_stores(configuration, route):
        if isinstance(store, dict):
            for entry in store.values():
                # Only the entry's own keys: a user's value can hold a field named like a compiled key.
                if isinstance(entry, dict):
                    found.update(key for key in entry if key in COMPILED_KEYS)
    return found


def report_client_compiled_keys(
    body: JsonValue,
    *,
    route: Literal["hog_function", "hog_flow"],
    user_id: int | None,
    impersonated: bool,
    credential_type: str,
) -> None:
    """Counts and logs a test invocation request body that carries compiled keys. Call it before validation strips them."""
    configuration = body.get("configuration") if isinstance(body, dict) else None
    keys = _compiled_input_keys(configuration, route)
    if not keys:
        return
    TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS.labels(route=route, auth=credential_type).inc()
    # Only the key names: the values are the caller's code.
    logger.info(
        "test_invocation_with_client_compiled_keys",
        route=route,
        auth=credential_type,
        # Under impersonation, user_id is the impersonated user rather than the staff member who sent it.
        user_id=user_id,
        impersonated=impersonated,
        keys=sorted(keys),
    )
