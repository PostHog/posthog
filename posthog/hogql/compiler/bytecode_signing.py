"""
Signatures for Hog bytecode that the CDP runtime executes.

The runtime in Node runs only bytecode that this server compiled. Proof of that is an HMAC beside each
`bytecode` value, under the key `bytecode_sig`, bound to the team that owns the bytecode.

What gets signed is decided by where a value came from, not by where it sits. The compiler returns
`ServerCompiledBytecode`, a list subclass, and `sign_compiled_bytecode` signs a `bytecode` value only
when every program in it has that type. A value parsed from a request body is a plain `list`, so
bytecode a client sent can never be signed, whatever serializer branch kept it. A plain list keeps a
signature it already carries only when that signature is valid for the same team, which covers stored
rows that are saved again unchanged.

The canonical form has to match `nodejs/src/cdp/utils/hog-bytecode-signature.ts` byte for byte.
`posthog/hogql/compiler/test/bytecode_signing_vectors.json` pins both sides to the same output.
"""

import re
import hmac
import math
import base64
import hashlib
from collections.abc import Sequence
from typing import Any, Union

SIGNATURE_KEY = "bytecode_sig"
SIGNATURE_VERSION = "v1"
# Templates belong to no team. Their bytecode runs inside workflow steps of every team.
TEMPLATE_SCOPE = "template"
BYTECODE_HEADERS = ("_H", "_h")
# Integers past this lose precision when Node parses the stored JSON, so they are formatted the way Node sees them.
_MAX_SAFE_INTEGER = 2**53 - 1
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

Scope = Union[int, str]


class ServerCompiledBytecode(list):
    """A program this process compiled. Request parsing never produces one."""


def _signing_keys() -> list[str]:
    from django.conf import settings

    return [key for key in getattr(settings, "HOG_BYTECODE_SIGNING_KEYS", []) if key]


def signing_is_configured() -> bool:
    return bool(_signing_keys())


def current_signing_keys() -> list[str]:
    """Only the key new signatures use. A signature that verifies with an older key still needs signing again."""
    return _signing_keys()[:1]


def _js_number(value: float) -> str:
    # Number::toString from ECMAScript, which JSON.stringify uses: the shortest digits that round-trip,
    # in plain notation for exponents from -7 to 20 and in exponent notation outside that range.
    if math.isnan(value) or math.isinf(value):
        raise ValueError("Bytecode cannot contain NaN or Infinity")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    # repr gives the shortest round-trip digits. Read them back without the decimal point or exponent.
    shortest = repr(abs(value))
    if "e" in shortest:
        digits_part, _, exp_part = shortest.partition("e")
        exp = int(exp_part)
    else:
        digits_part, exp = shortest, 0
    integer_part, _, fraction_part = digits_part.partition(".")
    digits = (integer_part + fraction_part).lstrip("0")
    # Position of the decimal point relative to the start of `digits`, as in the spec's `n`.
    leading_zeros = len(integer_part + fraction_part) - len((integer_part + fraction_part).lstrip("0"))
    n = len(integer_part) - leading_zeros + exp
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + digits
    e = n - 1
    exp_str = f"e{'+' if e >= 0 else '-'}{abs(e)}"
    if k == 1:
        return sign + digits + exp_str
    return sign + digits[0] + "." + digits[1:] + exp_str


def _js_string(value: str) -> str:
    import json

    encoded = json.dumps(value, ensure_ascii=False)
    # JSON.stringify writes a lone surrogate as an escape. Python writes it raw, which is not valid UTF-8.
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", encoded)


def canonical_json(value: Any) -> str:
    """JSON with sorted keys and no whitespace, with numbers and strings written as JSON.stringify writes them."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        number = int(value)
        if abs(number) <= _MAX_SAFE_INTEGER:
            return str(number)
        try:
            return _js_number(float(number))
        except OverflowError:
            raise ValueError("Bytecode cannot contain a number JSON cannot hold")
    if isinstance(value, float):
        return _js_number(value)
    if isinstance(value, str):
        return _js_string(str(value))
    if isinstance(value, list | tuple):
        return "[" + ",".join(canonical_json(item) for item in value) + "]"
    if isinstance(value, dict):
        # JavaScript sorts strings by UTF-16 code unit.
        keys = sorted((str(key) for key in value), key=lambda key: key.encode("utf-16-be", "surrogatepass"))
        return "{" + ",".join(f"{_js_string(key)}:{canonical_json(value[key])}" for key in keys) + "}"
    raise TypeError(f"Cannot sign a value of type {type(value).__name__}")


def _digest(key: str, scope: Scope, bytecode: Any) -> bytes:
    message = f"{SIGNATURE_VERSION}:{scope}:{canonical_json(bytecode)}"
    return hmac.new(key.encode(), message.encode("utf-8", "surrogatepass"), hashlib.sha256).digest()


def sign_bytecode(scope: Scope, bytecode: Any, keys: Sequence[str] | None = None) -> str | None:
    """The signature for `bytecode` owned by `scope`, or None when no signing key is configured."""
    keys = _signing_keys() if keys is None else keys
    if not keys:
        return None
    digest = _digest(keys[0], scope, bytecode)
    return f"{SIGNATURE_VERSION}.{base64.urlsafe_b64encode(digest).rstrip(b'=').decode()}"


def verify_bytecode(scope: Scope, bytecode: Any, signature: Any, keys: Sequence[str] | None = None) -> bool:
    keys = _signing_keys() if keys is None else keys
    if not isinstance(signature, str) or not signature.startswith(f"{SIGNATURE_VERSION}."):
        return False
    encoded = signature[len(SIGNATURE_VERSION) + 1 :]
    try:
        given = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        return any(hmac.compare_digest(given, _digest(key, scope, bytecode)) for key in keys)
    except (ValueError, TypeError, RecursionError):
        return False


def is_program(value: Any) -> bool:
    return isinstance(value, list) and len(value) > 0 and value[0] in BYTECODE_HEADERS


def _programs_compiled_here(value: Any) -> bool | None:
    """True when every program in `value` came from the compiler, False when one did not, None when there are none.

    An input's bytecode mirrors its value, so a dict or list input holds a program at each string
    and plain values everywhere else.
    """
    found: bool | None = None
    # Iterative, because stored configs and request bodies can nest deeper than the recursion limit.
    stack = [value]
    while stack:
        item = stack.pop()
        if is_program(item):
            if not isinstance(item, ServerCompiledBytecode):
                return False
            found = True
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return found


def sign_compiled_bytecode(scope: Scope, node: Any) -> Any:
    """
    Sign, in place, every `bytecode` value under `node` that the compiler produced in this process.

    Any other `bytecode` value keeps its signature only when the signature is valid for `scope`, so a
    value moved from another team or edited after signing loses it. Returns `node`.
    """
    keys = _signing_keys()
    if keys:
        # Without a key nothing can be checked either, so stored signatures stay as they are.
        _sign_node(scope, node, keys)
    return node


def _sign_node(scope: Scope, node: Any, keys: Sequence[str]) -> None:
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "bytecode" in item:
                bytecode = item["bytecode"]
                signature = _sign_if_compiled(scope, bytecode, keys)
                if signature:
                    item[SIGNATURE_KEY] = signature
                elif SIGNATURE_KEY in item and not verify_bytecode(scope, bytecode, item[SIGNATURE_KEY], keys):
                    del item[SIGNATURE_KEY]
            stack.extend(value for key, value in item.items() if key not in ("bytecode", SIGNATURE_KEY))
        elif isinstance(item, list):
            stack.extend(item)


def _sign_if_compiled(scope: Scope, bytecode: Any, keys: Sequence[str]) -> str | None:
    if not _programs_compiled_here(bytecode):
        return None
    try:
        return sign_bytecode(scope, bytecode, keys)
    except (ValueError, RecursionError):
        # A number the runtime cannot read back, or nesting too deep to encode. The value stays unsigned,
        # and the save still succeeds.
        return None


def has_program(value: Any) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if is_program(item):
            return True
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return False


def count_unsigned_programs(scope: Scope, nodes: Sequence[Any]) -> int:
    """How many `bytecode` values under `nodes` hold a program and carry no valid signature for `scope`."""
    keys = _signing_keys()
    count = 0
    stack = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "bytecode" in node and has_program(node["bytecode"]):
                if not verify_bytecode(scope, node["bytecode"], node.get(SIGNATURE_KEY), keys):
                    count += 1
            stack.extend(value for key, value in node.items() if key not in ("bytecode", SIGNATURE_KEY))
        elif isinstance(node, list):
            stack.extend(node)
    return count
