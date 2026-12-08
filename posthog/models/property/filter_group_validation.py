from __future__ import annotations

from typing import Any

import re2
from pydantic import ValidationError as PydanticValidationError

from posthog.schema import PropertyGroupFilter

# Keep aligned with `MAX_FILTER_GROUP_DEPTH` / `MAX_FILTER_GROUP_NODES` in
# `nodejs/src/logs/sampling/filter-group-match.ts` and
# `compile-rules.ts`. Both depth and breadth are bounded so an adversarially
# deep or wide filter_group cannot stack-overflow or CPU-burn the per-record
# evaluator in the Node ingestion worker. The breadth cap is the more
# realistic abuse vector — depth 1 with 10k sibling leaves passes the depth
# check but costs O(leaves) per log record.
MAX_FILTER_GROUP_DEPTH = 16
MAX_FILTER_GROUP_NODES = 256

# Leaf-value budget: a single `exact`/`in` leaf carrying a huge value array counts as
# one node but costs O(len(values)) per log record in the worker's matchExact — so the
# aggregate value count and each scalar's size are bounded independently of node count.
MAX_FILTER_GROUP_LEAF_VALUES = 256
MAX_FILTER_GROUP_VALUE_LENGTH = 1024


def filter_group_depth(node: Any, depth: int = 0) -> int:
    # Short-circuit once we've crossed the cap — we don't need the true depth,
    # just that it exceeds MAX_FILTER_GROUP_DEPTH. Prevents Python RecursionError
    # on adversarial payloads that pass pydantic-core (Rust) validation, which
    # has a more generous recursion limit than ours.
    if depth > MAX_FILTER_GROUP_DEPTH:
        return depth
    if not isinstance(node, dict):
        return depth
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        return depth
    max_child = depth
    for child in values:
        d = filter_group_depth(child, depth + 1)
        if d > max_child:
            max_child = d
    return max_child


def filter_group_node_count(node: Any) -> int:
    """Total node count across the filter group (groups + leaves). Short-circuits
    once the cap is exceeded so adversarial payloads don't get fully traversed."""
    if not isinstance(node, dict):
        return 1
    total = 1
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        return total
    for child in values:
        total += filter_group_node_count(child)
        if total > MAX_FILTER_GROUP_NODES:
            return total
    return total


def filter_group_leaf_value_count(node: Any) -> int:
    """Total count of leaf filter values across the tree (a scalar value counts as 1,
    a value array as its length). Short-circuits once the cap is exceeded."""
    if not isinstance(node, dict):
        return 0
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        leaf_value = node.get("value")
        if isinstance(leaf_value, list):
            return len(leaf_value)
        return 0 if leaf_value is None else 1
    total = 0
    for child in values:
        total += filter_group_leaf_value_count(child)
        if total > MAX_FILTER_GROUP_LEAF_VALUES:
            return total
    return total


def filter_group_has_leaf(node: Any, depth: int = 0) -> bool:
    """True when the tree holds at least one filter. The app always sends a group, so an
    empty one is the "no filters" case. Counts value-less leaves such as `is_set`."""
    if not isinstance(node, dict):
        return False
    if depth > MAX_FILTER_GROUP_DEPTH:
        return True
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        return bool(node)
    return any(filter_group_has_leaf(child, depth + 1) for child in values)


def filter_group_has_oversized_value(node: Any) -> bool:
    """True when any leaf filter value's string form exceeds MAX_FILTER_GROUP_VALUE_LENGTH."""
    if not isinstance(node, dict):
        return False
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        leaf_value = node.get("value")
        candidates = leaf_value if isinstance(leaf_value, list) else [leaf_value]
        return any(isinstance(v, str) and len(v) > MAX_FILTER_GROUP_VALUE_LENGTH for v in candidates)
    return any(filter_group_has_oversized_value(child) for child in values)


def filter_group_has_empty_group(node: Any) -> bool:
    """True when any group node in the tree has an empty `values` list. The worker's
    matchFilterGroup treats empty groups as no-match (dropping is irreversible, so
    vacuous filters fail closed), which makes a rule carrying one silently inert —
    worst on rate_limit, where `{"type": "AND", "values": []}` reads like "cap
    everything" but caps nothing.

    Recurses without a depth short-circuit of its own — callers must run the
    MAX_FILTER_GROUP_DEPTH check first so the tree is already bounded."""
    if not isinstance(node, dict):
        return False
    values = node.get("values")
    if not isinstance(values, list) or node.get("type") not in ("AND", "OR"):
        return False
    if len(values) == 0:
        return True
    return any(filter_group_has_empty_group(child) for child in values)


def filter_group_error(filter_group: Any) -> str | None:
    """Shape and size validation for a filter_group evaluated per record by the ingestion worker.

    Returns a message describing the problem, or None when the group is valid.
    """
    try:
        PropertyGroupFilter.model_validate(filter_group)
    except PydanticValidationError as e:
        return f"Invalid filter_group shape: {e.errors()[0]['msg']}"
    if filter_group_depth(filter_group) > MAX_FILTER_GROUP_DEPTH:
        return f"filter_group is nested too deeply (max depth {MAX_FILTER_GROUP_DEPTH})."
    if filter_group_node_count(filter_group) > MAX_FILTER_GROUP_NODES:
        return f"filter_group has too many nodes (max {MAX_FILTER_GROUP_NODES} groups + leaves)."
    if filter_group_leaf_value_count(filter_group) > MAX_FILTER_GROUP_LEAF_VALUES:
        return f"filter_group has too many filter values (max {MAX_FILTER_GROUP_LEAF_VALUES} across all filters)."
    if filter_group_has_oversized_value(filter_group):
        return f"filter_group contains a value longer than {MAX_FILTER_GROUP_VALUE_LENGTH} characters."
    return None


# Keep aligned with `lookupRecordValue` in `nodejs/src/logs/sampling/filter-group-match.ts`
# and `SupportedPropertyOperator` in `property-filter-match.ts`.
LOG_RECORD_LEAF_TYPES = frozenset({"log", "log_attribute", "log_resource_attribute"})

LOG_RECORD_OPERATORS = frozenset(
    {
        "exact",
        "is_not",
        "is_set",
        "is_not_set",
        "icontains",
        "not_icontains",
        "starts_with",
        "not_starts_with",
        "ends_with",
        "not_ends_with",
        "regex",
        "not_regex",
        "gt",
        "gte",
        "lt",
        "lte",
        "in",
        "not_in",
    }
)

_SUBSTRING_OPERATORS = frozenset(
    {"icontains", "not_icontains", "starts_with", "not_starts_with", "ends_with", "not_ends_with"}
)

_PATTERN_OPERATORS = _SUBSTRING_OPERATORS | {"regex", "not_regex"}
_COMPARISON_OPERATORS = frozenset({"gt", "gte", "lt", "lte"})

_RE2_QUIET = re2.Options()
_RE2_QUIET.log_errors = False


def log_record_filter_group_error(node: Any) -> str | None:
    """Rejects leaves the log record matcher can't evaluate. Call after `filter_group_error` bounds the tree."""
    if not isinstance(node, dict):
        return None
    values = node.get("values")
    if isinstance(values, list) and node.get("type") in ("AND", "OR"):
        for child in values:
            error = log_record_filter_group_error(child)
            if error:
                return error
        return None
    return _log_record_leaf_error(node)


# Log transformations run on every ingested record, so their filters allow only cheap operators and never read the body.
LOG_TRANSFORMATION_OPERATORS = frozenset(
    {"exact", "is_not", "in", "not_in", "is_set", "is_not_set", "gt", "gte", "lt", "lte"}
)
# Keep aligned with `lookup_record_value` in `rust/logs-ingestion/src/filter_group.rs`. Other `log` keys read the body.
_LOG_TRANSFORMATION_LOG_KEYS = frozenset({"severity_level", "severity_text", "level", "service_name", "service.name"})


def log_transformation_filter_group_error(node: Any) -> str | None:
    """Rejects leaves that are too expensive for a log transformation. Call after `log_record_filter_group_error`."""
    if not isinstance(node, dict):
        return None
    values = node.get("values")
    if isinstance(values, list) and node.get("type") in ("AND", "OR"):
        for child in values:
            error = log_transformation_filter_group_error(child)
            if error:
                return error
        return None
    key = node.get("key")
    if key == "message" or (node.get("type") == "log" and key not in _LOG_TRANSFORMATION_LOG_KEYS):
        return "Log transformation filters can't match on the log body. Filter on an attribute instead."
    operator = node.get("operator") or "exact"
    if operator not in LOG_TRANSFORMATION_OPERATORS:
        return f"Operator '{operator}' is not supported in log transformation filters."
    return None


def _log_record_leaf_error(node: dict[str, Any]) -> str | None:
    if node.get("type") not in LOG_RECORD_LEAF_TYPES:
        return f"Filter type '{node.get('type')}' is not supported on log records."
    operator = node.get("operator")
    if operator is not None and operator not in LOG_RECORD_OPERATORS:
        return f"Operator '{operator}' is not supported on log records."
    key = node.get("key")
    if not isinstance(key, str) or not key.strip():
        # An empty key never resolves to a record value, so the filter would never match.
        return "Log record filters need a property key."
    if len(key) > MAX_FILTER_GROUP_VALUE_LENGTH:
        return f"Property key is longer than {MAX_FILTER_GROUP_VALUE_LENGTH} characters."
    return _log_record_value_error(key, operator, node.get("value"))


def _log_record_value_error(key: Any, operator: Any, value: Any) -> str | None:
    if operator not in ("is_set", "is_not_set") and (value is None or value == []):
        # The matcher never matches a missing value, and an empty list matches every record.
        return f"Filter on '{key}' needs a value."
    if operator not in ("is_set", "is_not_set") and _has_blank_value(value):
        return f"Filter on '{key}' needs a non-empty value."
    if operator in _COMPARISON_OPERATORS and isinstance(value, list) and len(value) > 1:
        # The matcher stringifies a list, so [100, 200] parses as 100.
        return f"Operator '{operator}' takes a single value."
    if operator in _PATTERN_OPERATORS:
        return _log_record_pattern_error(key, operator, value)
    return None


def _has_blank_value(value: Any) -> bool:
    values = value if isinstance(value, list) else [value]
    return any(isinstance(v, str) and not v.strip() for v in values)


def _log_record_pattern_error(key: Any, operator: str, value: Any) -> str | None:
    if operator in _SUBSTRING_OPERATORS and isinstance(value, list) and len(value) > 1:
        # The matcher stringifies a list, so ["a", "b"] would match "a,b" rather than either value.
        return f"Operator '{operator}' takes a single value."
    if not str(value[0] if isinstance(value, list) else value).strip():
        # Every string contains "", so an empty pattern matches every record (or none, for the negated forms).
        return f"Filter on '{key}' needs a non-empty value."
    if operator in ("regex", "not_regex"):
        return _log_record_regex_error(value)
    return None


def _log_record_regex_error(pattern: Any) -> str | None:
    # The ingestion matcher compiles with RE2 and treats a pattern it rejects as never matching.
    if not isinstance(pattern, str):
        return "Regex filters need a single pattern string."
    try:
        re2.compile(pattern, options=_RE2_QUIET)
    except re2.error as e:
        # RE2 reports "b'<reason>: <fragment>'"; keep only the reason.
        reason = str(e).removeprefix("b'").split(":", 1)[0]
        return f"Invalid regular expression ({reason}). Lookarounds and backreferences are not supported."
    return None
