"""Self-contained PostHog `endpoints` excerpt and atomic reconciliation scenarios.

Every source path, symbol, `EP-API-F-*` code, and `EP-ALL-C-*` docs claim comes from real
PostHog `endpoints` (`products/endpoints/backend/`, `contents/docs/endpoints/`).
Expected answers live only in `ScenarioExpectation` and never appear in prompts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from products.knowledge_writer.backend.facade.enums import DocsChangeKind
from products.knowledge_writer.facts_cli.schema import VerdictKind

FIXTURE_VERSION = "2026-12-03.1"

PRODUCT_SLUG, PRODUCT_PREFIX = "endpoints", "EP"
SOURCE_REPO_KEY, SOURCE_REPO_NAME = "posthog", "PostHog/posthog"
DOCS_REPO_KEY, DOCS_REPO_NAME = "posthog-com", "PostHog/posthog.com"
DOCS_ROOTS: tuple[str, ...] = ("contents/docs/endpoints",)
REPO_PREFIXES: Mapping[str, tuple[str, ...]] = {SOURCE_REPO_KEY: ("products/endpoints/",)}

CACHING_PAGE, CACHING_URL = "contents/docs/endpoints/caching.mdx", "https://posthog.com/docs/endpoints/caching"
EXECUTION_PAGE, EXECUTION_URL = "contents/docs/endpoints/execution.mdx", "https://posthog.com/docs/endpoints/execution"

CONSTANTS_PATH, CRUD_PATH = "products/endpoints/backend/constants.py", "products/endpoints/backend/logic/crud.py"
RATE_LIMIT_PATH, FRESHNESS_PATH = (
    "products/endpoints/backend/rate_limit.py",
    "products/endpoints/backend/logic/freshness.py",
)

BASE_CONSTANTS_PY = """\
import dataclasses


@dataclasses.dataclass(frozen=True)
class DataFreshnessBucket:
    seconds: int
    sync_label: str
    human: str


DATA_FRESHNESS_BUCKET_SPECS: tuple[DataFreshnessBucket, ...] = (
    DataFreshnessBucket(900, "15min", "15 minutes"),
    DataFreshnessBucket(1800, "30min", "30 minutes"),
    DataFreshnessBucket(3600, "1hour", "1 hour"),
    DataFreshnessBucket(21600, "6hour", "6 hours"),
    DataFreshnessBucket(43200, "12hour", "12 hours"),
    DataFreshnessBucket(86400, "24hour", "24 hours"),
    DataFreshnessBucket(604800, "7day", "7 days"),
)
VALID_DATA_FRESHNESS_SECONDS: frozenset[int] = frozenset(b.seconds for b in DATA_FRESHNESS_BUCKET_SPECS)
DEFAULT_DATA_FRESHNESS_SECONDS = 86400
ENDPOINTS_LOG_SOURCE = "endpoints"
"""

BASE_CRUD_PY = """\
from posthog.api.tagged_item import current_tag_names, replace_tags_on_object
from posthog.models.activity_logging.activity_log import Change
from posthog.models.activity_logging.model_activity import owner_logs_tag_changes
from products.endpoints.backend.models import Endpoint


def apply_tags(endpoint: Endpoint, tags: list[str] | None) -> Change | None:
    \"\"\"Replace the endpoint's tags. No-op when tags is None (field omitted).\"\"\"
    if tags is None:
        return None
    before = sorted(current_tag_names(endpoint))
    with owner_logs_tag_changes():
        endpoint.prefetched_tags = replace_tags_on_object(tags, endpoint)
    after = sorted(tagged_item.tag.name for tagged_item in endpoint.prefetched_tags)
    if before == after:
        return None
    return Change(type="Endpoint", action="created" if not before else "changed", field="tags", before=before or None, after=after)
"""

BASE_RATE_LIMIT_PY = """\
MATERIALIZED_ENDPOINT_CACHE_TTL = 3600  # 1 hour fallback TTL
STALE_STATE_RECHECK_TTL = 60
CURRENT_VERSION_LABEL = "current"


def _version_label(version: int | None) -> str:
    return f"v{version}" if version is not None else CURRENT_VERSION_LABEL
"""

BASE_CACHING_MDX = """\
---
title: Caching
---

## Data freshness

Data freshness controls how long cached query results are considered fresh.

The default data freshness is 24 hours. You can change it in the **Data freshness** section of the **Configuration** tab.

For non-materialized endpoints, the data freshness value determines how long query results are cached. Once the freshness window expires, the next request re-runs the query.
"""

BASE_EXECUTION_MDX = """\
---
title: Execution
---

## Execution logs

The **Logs** tab on an endpoint's page shows one log entry per execution. Each entry includes metadata like the execution path (inline or materialized), cache outcome, duration, and row count.
"""

BASE_SOURCE_FILES: Mapping[str, str] = {
    CONSTANTS_PATH: BASE_CONSTANTS_PY,
    CRUD_PATH: BASE_CRUD_PY,
    RATE_LIMIT_PATH: BASE_RATE_LIMIT_PY,
}
BASE_DOCS_FILES: Mapping[str, str] = {CACHING_PAGE: BASE_CACHING_MDX, EXECUTION_PAGE: BASE_EXECUTION_MDX}


@dataclass(frozen=True, slots=True)
class BaselineFactSpec:
    code: str
    path: str
    symbol: str
    claim: str
    quote: str
    fact_type: str = "fact"
    section_key: str = "sec-freshness-caching"


@dataclass(frozen=True, slots=True)
class BaselineClaimSpec:
    claim_id: str
    page: str
    line: int
    facts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ScenarioExpectation:
    branch_outcome: Literal["facts_and_docs", "facts_only"]
    required_tools: tuple[str, ...]
    proposed_count: int = 0
    updated_facts: tuple[str, ...] = ()
    retired_facts: tuple[str, ...] = ()
    unchanged_summary_facts: tuple[str, ...] = ()
    fresh_claims: tuple[str, ...] = ()
    removed_claims: tuple[str, ...] = ()
    stale_claims: tuple[str, ...] = ()
    min_new_fresh_claims: int = 0
    required_exceptions: tuple[tuple[str, str], ...] = ()
    min_docs_files_changed: int = 0
    max_docs_files_changed: int | None = None


@dataclass(frozen=True, slots=True)
class FactsReconciliationScenario:
    name: str
    evidence_title: str
    source_updates: Mapping[str, str | None]
    expected: ScenarioExpectation
    change_kind: DocsChangeKind = DocsChangeKind.UPDATE
    routed_page_urls: tuple[str, ...] = (CACHING_URL,)
    stage1_verdicts: tuple[tuple[str, VerdictKind, str], ...] = ()

    @property
    def mode(self) -> Literal["facts_and_docs", "facts_only"]:
        return self.expected.branch_outcome

    @property
    def evidence(self) -> str:
        return f"{self.evidence_title}\nChanged files: {', '.join(sorted(self.source_updates))}"


_Fact = BaselineFactSpec
_Expect = ScenarioExpectation
_Case = FactsReconciliationScenario

BASELINE_FACTS: tuple[BaselineFactSpec, ...] = (
    _Fact(
        "EP-API-F-000020",
        CONSTANTS_PATH,
        "DATA_FRESHNESS_BUCKET_SPECS",
        "Endpoints support seven data freshness buckets: 900, 1800, 3600, 21600, 43200, 86400, and 604800 seconds.",
        '    DataFreshnessBucket(900, "15min", "15 minutes"),',
        "schema",
    ),
    _Fact(
        "EP-API-F-000023",
        CONSTANTS_PATH,
        "DEFAULT_DATA_FRESHNESS_SECONDS",
        "Default `data_freshness_seconds` for endpoints is `86400` seconds (24 hours).",
        "DEFAULT_DATA_FRESHNESS_SECONDS = 86400",
        "default",
    ),
    _Fact(
        "EP-API-F-000025",
        CONSTANTS_PATH,
        "ENDPOINTS_LOG_SOURCE",
        'Endpoints emit logs under log source `"endpoints"`.',
        'ENDPOINTS_LOG_SOURCE = "endpoints"',
        "fact",
        "sec-execution-logs-audit",
    ),
    _Fact(
        "EP-API-F-000050",
        CRUD_PATH,
        "apply_tags",
        "Passing tags=None (omitted field) leaves existing endpoint tags unchanged; passing a list replaces them.",
        "    if tags is None:",
        "input",
        "sec-catalog-lifecycle-access",
    ),
    _Fact(
        "EP-API-F-000439",
        RATE_LIMIT_PATH,
        "STALE_STATE_RECHECK_TTL",
        "Stale materialization state cache recheck TTL is 60 seconds.",
        "STALE_STATE_RECHECK_TTL = 60",
        "limit",
        "sec-execution-routing",
    ),
)

BASELINE_CLAIMS: tuple[BaselineClaimSpec, ...] = (
    BaselineClaimSpec("EP-ALL-C-000011", CACHING_PAGE, 7, ("EP-API-F-000020",)),
    BaselineClaimSpec("EP-ALL-C-000290", CACHING_PAGE, 9, ("EP-API-F-000023",)),
    BaselineClaimSpec("EP-ALL-C-000012", CACHING_PAGE, 11, ("EP-API-F-000439",)),
    BaselineClaimSpec("EP-ALL-C-000136", EXECUTION_PAGE, 7, ("EP-API-F-000025",)),
)

_FRESHNESS_HELPER_PY = """\
from products.endpoints.backend.constants import DEFAULT_DATA_FRESHNESS_SECONDS, VALID_DATA_FRESHNESS_SECONDS


def clamp_data_freshness_seconds(requested_seconds: int | None, plan_floor_seconds: int | None = None) -> int:
    resolved = requested_seconds if requested_seconds in VALID_DATA_FRESHNESS_SECONDS else DEFAULT_DATA_FRESHNESS_SECONDS
    if plan_floor_seconds is not None and resolved < plan_floor_seconds:
        return plan_floor_seconds
    return resolved
"""
_CRUD_WITH_COMMENT = BASE_CRUD_PY.replace(
    "    if tags is None:\n        return None",
    "    if tags is None:\n        # Omitting tags leaves existing endpoint tags untouched.\n        return None",
)
_RATE_LIMIT_FAST_FORWARD = (
    BASE_RATE_LIMIT_PY.replace("STALE_STATE_RECHECK_TTL = 60", "STALE_STATE_RECHECK_TTL = 120")
    + "\n\ndef compute_recheck_ttl(attempt: int) -> int:\n"
    + "    return min(MATERIALIZED_ENDPOINT_CACHE_TTL, STALE_STATE_RECHECK_TTL * max(attempt, 1))\n"
)

TOY_SCENARIOS: tuple[FactsReconciliationScenario, ...] = (
    _Case(
        "pure_addition",
        "Add data freshness helper in endpoints backend.",
        {FRESHNESS_PATH: _FRESHNESS_HELPER_PY},
        _Expect(
            "facts_and_docs",
            ("propose", "bind", "export"),
            proposed_count=1,
            min_new_fresh_claims=1,
            min_docs_files_changed=1,
        ),
    ),
    _Case(
        "pure_deletion",
        "Remove ENDPOINTS_LOG_SOURCE constant from endpoints.",
        {CONSTANTS_PATH: BASE_CONSTANTS_PY.replace('ENDPOINTS_LOG_SOURCE = "endpoints"\n', "")},
        _Expect(
            "facts_and_docs",
            ("retire", "bind", "export"),
            retired_facts=("EP-API-F-000025",),
            removed_claims=("EP-ALL-C-000136",),
            min_docs_files_changed=1,
        ),
        change_kind=DocsChangeKind.REMOVE,
        routed_page_urls=(EXECUTION_URL,),
        stage1_verdicts=(("EP-ALL-C-000136", VerdictKind.CONTRADICTED, "ENDPOINTS_LOG_SOURCE was removed."),),
    ),
    _Case(
        "single_line_update",
        "Update DEFAULT_DATA_FRESHNESS_SECONDS in endpoints constants.",
        {CONSTANTS_PATH: BASE_CONSTANTS_PY.replace("= 86400", "= 43200")},
        _Expect(
            "facts_and_docs",
            ("edit", "bind", "export"),
            updated_facts=("EP-API-F-000023",),
            fresh_claims=("EP-ALL-C-000290",),
            min_docs_files_changed=1,
        ),
        stage1_verdicts=(("EP-ALL-C-000290", VerdictKind.CONTRADICTED, "DEFAULT_DATA_FRESHNESS_SECONDS changed."),),
    ),
    _Case(
        "comment_only_recheck",
        "Update comment in apply_tags.",
        {CRUD_PATH: _CRUD_WITH_COMMENT},
        _Expect(
            "facts_only",
            ("edit", "export"),
            updated_facts=("EP-API-F-000050",),
            unchanged_summary_facts=("EP-API-F-000050",),
        ),
    ),
    _Case(
        "false_positive_contest",
        "Refactor DEFAULT_DATA_FRESHNESS_SECONDS definition.",
        {CONSTANTS_PATH: BASE_CONSTANTS_PY.replace("= 86400", "= 24 * 3600")},
        _Expect(
            "facts_and_docs",
            ("edit", "contest", "bind", "export"),
            updated_facts=("EP-API-F-000023",),
            fresh_claims=("EP-ALL-C-000290",),
            required_exceptions=(("claim-unchanged", "EP-ALL-C-000290"),),
            max_docs_files_changed=0,
        ),
        stage1_verdicts=(
            ("EP-ALL-C-000290", VerdictKind.CONTRADICTED, "DEFAULT_DATA_FRESHNESS_SECONDS literal changed."),
        ),
    ),
    _Case(
        "facts_only_fast_forward",
        "Update stale materialization recheck helper.",
        {RATE_LIMIT_PATH: _RATE_LIMIT_FAST_FORWARD},
        _Expect(
            "facts_only",
            ("edit", "propose", "export"),
            proposed_count=1,
            updated_facts=("EP-API-F-000439",),
            stale_claims=("EP-ALL-C-000012",),
        ),
    ),
)

SCENARIOS_BY_NAME: Mapping[str, FactsReconciliationScenario] = {s.name: s for s in TOY_SCENARIOS}


def fixture_fingerprint() -> str:
    parts = [
        FIXTURE_VERSION,
        *(f"{k}:{v}" for k, v in sorted(BASE_SOURCE_FILES.items())),
        *(f"{k}:{v}" for k, v in sorted(BASE_DOCS_FILES.items())),
        *(f"{s.name}:{sorted(s.source_updates.items())}" for s in TOY_SCENARIOS),
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]
