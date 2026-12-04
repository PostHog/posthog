"""Named, environment-configurable byte, count, LLM, and timeout bounds for derived-knowledge workflows."""

from __future__ import annotations

import os


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if value < minimum:
        return default
    if maximum is not None and value > maximum:
        return maximum
    return value


# Staged change and SeaweedFS artifact bounds
MAX_FACTS_CHANGE_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_FACTS_CHANGE_BYTES",
    25 * 1024 * 1024,
    maximum=50 * 1024 * 1024,
)
MAX_FACTS_FILE_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_FACTS_FILE_BYTES",
    8 * 1024 * 1024,
    maximum=25 * 1024 * 1024,
)
MAX_FACTS_CHANGED_FILES = _env_int("KNOWLEDGE_WRITER_MAX_FACTS_CHANGED_FILES", 32, maximum=200)
MAX_FACTS_PATH_BYTES = _env_int("KNOWLEDGE_WRITER_MAX_FACTS_PATH_BYTES", 255, maximum=512)

# GitHub GraphQL blob and materialized workspace bounds
MAX_FACTS_BLOB_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_FACTS_BLOB_BYTES",
    16 * 1024 * 1024,
    maximum=64 * 1024 * 1024,
)
MAX_SOURCE_FILE_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_SOURCE_FILE_BYTES",
    2 * 1024 * 1024,
    maximum=16 * 1024 * 1024,
)
MAX_MATERIALIZED_WORKSPACE_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_MATERIALIZED_WORKSPACE_BYTES",
    64 * 1024 * 1024,
    maximum=256 * 1024 * 1024,
)
MAX_PRECHECK_SOURCE_FILES = _env_int("KNOWLEDGE_WRITER_MAX_PRECHECK_SOURCE_FILES", 200, maximum=1_000)
MAX_PRECHECK_PRODUCTS = _env_int("KNOWLEDGE_WRITER_MAX_PRECHECK_PRODUCTS", 5, maximum=25)
MAX_PRECHECK_DIFF_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_PRECHECK_DIFF_BYTES",
    16 * 1024 * 1024,
    maximum=32 * 1024 * 1024,
)

# Inline Judge / Groom LLM and triaged payload bounds
MAX_INLINE_JUDGE_CLAIMS = _env_int("KNOWLEDGE_WRITER_MAX_INLINE_JUDGE_CLAIMS", 20, maximum=200)
MAX_INLINE_GROOM_CLAIMS = _env_int("KNOWLEDGE_WRITER_MAX_INLINE_GROOM_CLAIMS", 20, maximum=200)
MAX_TRIAGED_ITEMS_PER_BUCKET = _env_int("KNOWLEDGE_WRITER_MAX_TRIAGED_ITEMS_PER_BUCKET", 500, maximum=2_000)
MAX_TRIAGED_ENV_BYTES = _env_int(
    "KNOWLEDGE_WRITER_MAX_TRIAGED_ENV_BYTES",
    64 * 1024,
    maximum=96 * 1024,
)

# Temporal workflow payload, evidence, PR formatting, and activity timeout bounds
MAX_SUGGESTED_PAGE_URLS = _env_int("KNOWLEDGE_WRITER_MAX_SUGGESTED_PAGE_URLS", 100, maximum=500)
MAX_EVIDENCE_CHARACTERS = _env_int("KNOWLEDGE_WRITER_MAX_EVIDENCE_CHARACTERS", 16_000, maximum=64_000)
MAX_UNMAPPED_EVIDENCE_ITEMS = _env_int("KNOWLEDGE_WRITER_MAX_UNMAPPED_EVIDENCE_ITEMS", 25, maximum=200)
MAX_DOCS_CHECK_WAITERS = _env_int("KNOWLEDGE_WRITER_MAX_DOCS_CHECK_WAITERS", 500, maximum=2_000)
MAX_PR_LISTED_EXCEPTIONS = _env_int("KNOWLEDGE_WRITER_MAX_PR_LISTED_EXCEPTIONS", 50, maximum=200)
SETTLE_ACTIVITY_TIMEOUT_MINUTES = _env_int("KNOWLEDGE_WRITER_SETTLE_TIMEOUT_MINUTES", 5, maximum=15)
