"""Named scalability, byte, depth, and subprocess limits for `facts_cli`."""

from __future__ import annotations

import os


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value >= minimum else default


# Graph traversal and cross-product links bounds
MAX_GRAPH_HOP_DEPTH = _env_int("FACTS_MAX_GRAPH_HOP_DEPTH", 6)
MAX_PORT_FANOUT = _env_int("FACTS_MAX_PORT_FANOUT", 128)
MAX_CALLERS_PER_SYMBOL = _env_int("FACTS_MAX_CALLERS_PER_SYMBOL", 128)
MAX_SIBLING_EXPANSION_PER_DEF = _env_int("FACTS_MAX_SIBLING_EXPANSION_PER_DEF", 64)
MAX_GRAPH_VISITED_FACTS = _env_int("FACTS_MAX_GRAPH_VISITED_FACTS", 2_000)
MAX_REACHED_CLAIMS = _env_int("FACTS_MAX_REACHED_CLAIMS", 500)

# Links file bounds
MAX_LINKS_FILE_BYTES = _env_int("FACTS_MAX_LINKS_FILE_BYTES", 16 * 1024 * 1024)
MAX_LINKS_TOTAL_BYTES = _env_int("FACTS_MAX_LINKS_TOTAL_BYTES", 64 * 1024 * 1024)
MAX_LINKS_TOTAL_EDGES = _env_int("FACTS_MAX_LINKS_TOTAL_EDGES", 250_000)

# MDX and source slicing bounds
MAX_MDX_FILE_BYTES = _env_int("FACTS_MAX_MDX_FILE_BYTES", 2 * 1024 * 1024)
MAX_MDX_PIECES_PER_PAGE = _env_int("FACTS_MAX_MDX_PIECES_PER_PAGE", 2_000)
MAX_MDX_LCS_CELLS = _env_int("FACTS_MAX_MDX_LCS_CELLS", 250_000)
MAX_SYMBOL_SCAN_LINES = _env_int("FACTS_MAX_SYMBOL_SCAN_LINES", 2_500)
MAX_SOURCE_FILE_BYTES = _env_int("FACTS_MAX_SOURCE_FILE_BYTES", 2 * 1024 * 1024)
MAX_REPO_SCAN_FILES = _env_int("FACTS_MAX_REPO_SCAN_FILES", 5_000)

# Register, staged change, diff, and stdin bounds
MAX_JSONL_SHARD_BYTES = _env_int("FACTS_MAX_JSONL_SHARD_BYTES", 16 * 1024 * 1024)
MAX_JSONL_LINES = _env_int("FACTS_MAX_JSONL_LINES", 100_000)
MAX_DOCSMAP_BYTES = _env_int("FACTS_MAX_DOCSMAP_BYTES", 16 * 1024 * 1024)
MAX_YAML_FILE_BYTES = _env_int("FACTS_MAX_YAML_FILE_BYTES", 8 * 1024 * 1024)
MAX_DIFF_FILE_BYTES = _env_int("FACTS_MAX_DIFF_FILE_BYTES", 16 * 1024 * 1024)
MAX_STDIN_BYTES = _env_int("FACTS_MAX_STDIN_BYTES", 10 * 1024 * 1024)
MAX_STDIN_BATCH_ITEMS = _env_int("FACTS_MAX_STDIN_BATCH_ITEMS", 1_000)
MAX_FACTS_CHANGE_BYTES = _env_int("FACTS_MAX_FACTS_CHANGE_BYTES", 25 * 1024 * 1024)
MAX_FACTS_FILE_BYTES = _env_int("FACTS_MAX_FACTS_FILE_BYTES", 8 * 1024 * 1024)

# Query and subprocess bounds
MAX_QUERY_TEXT_CHARS = _env_int("FACTS_MAX_QUERY_TEXT_CHARS", 8_192)
MAX_QUERY_LIMIT = _env_int("FACTS_MAX_QUERY_LIMIT", 200)
MAX_NUMERIC_NEEDLE_DIGITS = _env_int("FACTS_MAX_NUMERIC_NEEDLE_DIGITS", 20)
GIT_SUBPROCESS_TIMEOUT_SECONDS = _env_int("FACTS_GIT_TIMEOUT_SECONDS", 30)
