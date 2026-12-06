from collections.abc import Mapping
from typing import Any, Literal

import structlog
from prometheus_client import Counter

logger = structlog.get_logger(__name__)

COMPILED_KEYS = frozenset({"bytecode", "transpiled", "bytecode_contract", "bytecode_error"})

# The server compiles these keys and drops them from the request. The app's test panel sends back the compiled code
# it loaded, so this counts normal traffic too: read it next to a Hog VM refusal, not as a signal on its own.
TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS = Counter(
    "cdp_test_invocations_with_client_compiled_keys_total",
    "Test invocations whose request body had compiled keys (bytecode, transpiled) before the server removed them",
    labelnames=["route", "auth"],
)


def _compiled_keys_in(value: object) -> set[str]:
    found: set[str] = set()
    pending = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            found.update(key for key in node if key in COMPILED_KEYS)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return found


def report_client_compiled_keys(
    body: Mapping[str, Any] | list[Any],
    *,
    route: Literal["hog_function", "hog_flow"],
    user_id: int | None,
    credential_type: str,
) -> None:
    """Counts and logs a test invocation request body that carries compiled keys. Call it before validation strips them."""
    configuration = body.get("configuration") if isinstance(body, Mapping) else None
    keys = _compiled_keys_in(configuration)
    if not keys:
        return
    TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS.labels(route=route, auth=credential_type).inc()
    # Only the key names: the values are the caller's code.
    logger.info(
        "test_invocation_with_client_compiled_keys",
        route=route,
        auth=credential_type,
        user_id=user_id,
        keys=sorted(keys),
    )
