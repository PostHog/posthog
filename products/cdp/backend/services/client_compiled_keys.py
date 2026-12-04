from typing import Literal

import structlog
from prometheus_client import Counter

logger = structlog.get_logger(__name__)

type JSONValue = dict[str, JSONValue] | list[JSONValue] | str | int | float | bool | None

COMPILED_KEYS = frozenset({"bytecode", "transpiled", "bytecode_contract", "bytecode_error"})

# The server compiles these keys and drops them from the request. The app's test panel sends back the compiled code
# it loaded, so this counts normal traffic too: read it next to a Hog VM refusal, not as a signal on its own.
TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS = Counter(
    "cdp_test_invocations_with_client_compiled_keys_total",
    "Test invocations whose request body had compiled keys (bytecode, transpiled) before the server removed them",
    labelnames=["route", "auth"],
)

_AUTH_LABELS = {
    "SessionAuthentication": "session",
    "PersonalAPIKeyAuthentication": "personal_api_key",
    "OAuthAccessTokenAuthentication": "oauth",
}

# Bounds the walk on a crafted body. The UI sends a few hundred nodes.
_MAX_NODES = 20_000


def _compiled_keys_in(value: JSONValue) -> set[str]:
    found: set[str] = set()
    pending = [value]
    visited = 0
    while pending and visited < _MAX_NODES:
        node = pending.pop()
        visited += 1
        if isinstance(node, dict):
            found.update(key for key in node if key in COMPILED_KEYS)
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return found


def report_client_compiled_keys(
    body: JSONValue,
    *,
    route: Literal["hog_function", "hog_flow"],
    team_id: int,
    user_id: int | None,
    authenticator_name: str,
) -> None:
    """Counts and logs a test invocation request body that carries compiled keys. Call it before validation strips them."""
    configuration = body.get("configuration") if isinstance(body, dict) else None
    keys = _compiled_keys_in(configuration)
    if not keys:
        return
    auth = _AUTH_LABELS.get(authenticator_name, "other")
    TEST_INVOCATIONS_WITH_CLIENT_COMPILED_KEYS.labels(route=route, auth=auth).inc()
    # Only the key names: the values are the caller's code.
    logger.info(
        "test_invocation_with_client_compiled_keys",
        route=route,
        auth=auth,
        team_id=team_id,
        user_id=user_id,
        keys=sorted(keys),
    )
