"""
Constants for session recording functionality.
"""

from products.session_replay.backend.facade.contracts import (  # noqa: F401 -- kept importable from here for replay code
    DEFAULT_TOTAL_EVENTS_PER_QUERY,
    EXTRA_SUMMARY_EVENT_FIELDS,
    MAX_TOTAL_EVENTS_PER_QUERY,
)

# Columns that are useful to building context or/and filtering, but would be excessive for the LLM
COLUMNS_TO_REMOVE_FROM_LLM_CONTEXT = [
    "elements_chain",
    "$exception_sources",
    "$exception_fingerprint_record",
    "$exception_functions",
]
