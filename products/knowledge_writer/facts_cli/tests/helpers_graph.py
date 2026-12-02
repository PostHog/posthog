"""Port-linked, code-reference, and procedure-graph workspace fixtures for impact and check tests."""

from __future__ import annotations

import json
from dataclasses import dataclass

import yaml

from .helpers_forms import PRODUCT, SampleWorkspace, _git, make_fact_row, make_piece, with_env

SYNCS_PAGE = "contents/docs/sample-product/syncs.mdx"
PROGRESS_PAGE = "contents/docs/sample-product/progress.mdx"
CHUNK_CACHE_PAGE = "contents/docs/sample-product/chunk-cache.mdx"
LIMIT_OVERRIDE_PAGE = "contents/docs/sample-product/limit-override.mdx"
LIMIT_GUARD_PAGE = "contents/docs/sample-product/limit-guard.mdx"
QUOTA_FLOOR_PAGE = "contents/docs/sample-product/quota-floor.mdx"
QUOTA_PLAN_PAGE = "contents/docs/sample-product/quota-plan.mdx"
QUOTA_REPORT_PAGE = "contents/docs/sample-product/quota-report.mdx"
QUOTA_OTHER_PAGE = "contents/docs/sample-product/quota-other.mdx"
QUOTA_SUBSTRING_PAGE = "contents/docs/sample-product/quota-substring.mdx"
QUOTA_FLOOR_PATH = "products/sample_product/backend/quota_floor.py"
QUOTA_FLOOR_PY = "def zorblat_quota_floor(n: int) -> int:\n    return max(n, 1)\n"
QUOTA_REPORT_PATH = "products/sample_product/backend/quota_report.py"
QUOTA_REPORT_PY = (
    'def zorblat_quota_report(n: int) -> str:\n    planned = zorblat_quota_plan(n)\n    return f"quota:{planned}"\n'
)
BILLING_PAGE = "contents/docs/billing/metering.mdx"
BILLING_SENTENCE = "Billing meters each ingested batch against the batch byte limit."
PING_PAGE = "contents/docs/sample-product/ping.mdx"
PONG_PAGE = "contents/docs/sample-product/pong.mdx"
BATCHING_GUIDE_PAGE = "contents/docs/sample-product/guides/batching.mdx"
UNRELATED_GUIDE_PAGE = "contents/docs/sample-product/guides/unrelated.mdx"


@dataclass(frozen=True, kw_only=True, slots=True)
class LinkedFact:
    code: str
    surface: str
    path: str
    symbol: str
    source: str
    quote: str
    summary: str
    ports: tuple[tuple[str, str, str], ...]  # (kind, direction, key), one fact row per port; no ports, one row
    page: str
    title: str
    sentence: str
    claim_id: str


LINKED_FACTS: tuple[LinkedFact, ...] = (
    # The chain: PROD-API-F-0002 writes the store key, PROD-PY-F-0101 reads it and emits the event,
    # PROD-UI-F-0101 handles the event.
    LinkedFact(
        code="PROD-PY-F-0101",
        surface="PY",
        path="products/sample_product/backend/chunker.py",
        symbol="plan_chunks",
        source="def plan_chunks(total_bytes: int) -> int:\n    return total_bytes // batch_limit() + 1\n",
        quote="return total_bytes // batch_limit() + 1",
        summary="Plans sync chunks from the configured batch byte limit.",
        ports=(("store", "read", "config:MAX_BATCH_BYTES"), ("event", "emit", "sync_chunk_planned")),
        page=SYNCS_PAGE,
        title="Syncs",
        sentence="Sync jobs split large payloads into planned chunks.",
        claim_id="CLM-101",
    ),
    LinkedFact(
        code="PROD-UI-F-0101",
        surface="UI",
        path="products/sample_product/frontend/SyncProgress.tsx",
        symbol="SyncProgress",
        source="export function SyncProgress(): JSX.Element {\n    return <div>sync_chunk_planned</div>\n}\n",
        quote="return <div>sync_chunk_planned</div>",
        summary="Shows sync progress when a chunk is planned.",
        ports=(("event", "handle", "sync_chunk_planned"),),
        page=PROGRESS_PAGE,
        title="Sync progress",
        sentence="The progress view updates as each chunk is planned.",
        claim_id="CLM-102",
    ),
    # Decoy: same key as the event but a different kind, so it must not be reached from the chain.
    LinkedFact(
        code="PROD-PY-F-0102",
        surface="PY",
        path="products/sample_product/backend/chunk_cache.py",
        symbol="cached_chunk_plan",
        source='def cached_chunk_plan() -> str:\n    return cache.get("sync_chunk_planned")\n',
        quote='return cache.get("sync_chunk_planned")',
        summary="Reads the cached chunk plan.",
        ports=(("store", "read", "sync_chunk_planned"),),
        page=CHUNK_CACHE_PAGE,
        title="Chunk cache",
        sentence="Cached chunk plans are reused between syncs.",
        claim_id="CLM-103",
    ),
    # Decoy: writes the same store key as PROD-API-F-0002, the same side of the port, so it must not be reached.
    LinkedFact(
        code="PROD-PY-F-0103",
        surface="PY",
        path="products/sample_product/backend/limit_override.py",
        symbol="override_batch_limit",
        source="def override_batch_limit(value: int) -> None:\n    store.set(LIMIT_KEY, value)\n",
        quote="store.set(LIMIT_KEY, value)",
        summary="Overrides the configured batch byte limit.",
        ports=(("store", "write", "config:MAX_BATCH_BYTES"),),
        page=LIMIT_OVERRIDE_PAGE,
        title="Limit override",
        sentence="Admins can override the batch byte limit.",
        claim_id="CLM-104",
    ),
    # A guard on the store key PROD-API-F-0002 writes: a consuming direction, so it is reached.
    LinkedFact(
        code="PROD-PY-F-0104",
        surface="PY",
        path="products/sample_product/backend/limit_guard.py",
        symbol="check_batch_limit",
        source="def check_batch_limit(size: int) -> bool:\n    return size <= batch_limit()\n",
        quote="return size <= batch_limit()",
        summary="Rejects batches over the configured byte limit.",
        ports=(("store", "guard", "config:MAX_BATCH_BYTES"),),
        page=LIMIT_GUARD_PAGE,
        title="Limit guard",
        sentence="Oversized batches are rejected before upload.",
        claim_id="CLM-107",
    ),
    # A code-reference chain with no ports: zorblat_quota_report calls zorblat_quota_plan, which calls
    # zorblat_quota_floor. The names are distinctive because matching is by identifier.
    LinkedFact(
        code="PROD-PY-F-0110",
        surface="PY",
        path=QUOTA_FLOOR_PATH,
        symbol="zorblat_quota_floor",
        source=QUOTA_FLOOR_PY,
        quote="return max(n, 1)",
        summary="Never plans fewer than one chunk.",
        ports=(),
        page=QUOTA_FLOOR_PAGE,
        title="Quota floor",
        sentence="Every sync plans at least one chunk.",
        claim_id="CLM-110",
    ),
    LinkedFact(
        code="PROD-PY-F-0111",
        surface="PY",
        path="products/sample_product/backend/quota_plan.py",
        symbol="zorblat_quota_plan",
        source="def zorblat_quota_plan(n: int) -> int:\n    base = zorblat_quota_floor(n)\n    return base * 2\n",
        quote="return base * 2",
        summary="Doubles the chunk floor for each plan.",
        ports=(),
        page=QUOTA_PLAN_PAGE,
        title="Quota plan",
        sentence="Each plan doubles the chunk floor.",
        claim_id="CLM-111",
    ),
    LinkedFact(
        code="PROD-PY-F-0112",
        surface="PY",
        path=QUOTA_REPORT_PATH,
        symbol="zorblat_quota_report",
        source=QUOTA_REPORT_PY,
        quote='return f"quota:{planned}"',
        summary="Reports the planned quota as text.",
        ports=(),
        page=QUOTA_REPORT_PAGE,
        title="Quota report",
        sentence="The quota report shows the planned quota.",
        claim_id="CLM-112",
    ),
    # Decoy: calls a longer identifier that merely contains `zorblat_quota_floor` as a substring.
    LinkedFact(
        code="PROD-PY-F-0113",
        surface="PY",
        path="products/sample_product/backend/quota_other.py",
        symbol="zorblat_unrelated_total",
        source=(
            "def zorblat_unrelated_total(n: int) -> int:\n"
            "    extra = zorblat_quota_floor_extra(n)\n"
            "    return extra + 3\n"
        ),
        quote="return extra + 3",
        summary="Adds a fixed margin to a total.",
        ports=(),
        page=QUOTA_OTHER_PAGE,
        title="Quota other",
        sentence="Totals carry a fixed margin.",
        claim_id="CLM-113",
    ),
    # Decoy: its symbol name and body contain `zorblat_quota_floor` only as a substring of another identifier.
    LinkedFact(
        code="PROD-PY-F-0114",
        surface="PY",
        path="products/sample_product/backend/quota_substring.py",
        symbol="zorblat_quota_floor_display",
        source=(
            "def zorblat_quota_floor_display(n: int) -> str:\n"
            "    zorblat_quota_floor_label = str(n)\n"
            "    return zorblat_quota_floor_label\n"
        ),
        quote="return zorblat_quota_floor_label",
        summary="Formats a quota floor label for display.",
        ports=(),
        page=QUOTA_SUBSTRING_PAGE,
        title="Quota substring",
        sentence="Quota floor labels display the planned count.",
        claim_id="CLM-114",
    ),
    # A two-fact cycle: PROD-UI-F-0102 emits a key PROD-UI-F-0103 handles, and the other way round.
    LinkedFact(
        code="PROD-UI-F-0102",
        surface="UI",
        path="products/sample_product/frontend/PingButton.tsx",
        symbol="PingButton",
        source='export function PingButton(): JSX.Element {\n    return <button data-event="sync_ping" />\n}\n',
        quote='return <button data-event="sync_ping" />',
        summary="Sends a sync ping and listens for the pong.",
        ports=(("event", "emit", "sync_ping"), ("event", "handle", "sync_pong")),
        page=PING_PAGE,
        title="Ping",
        sentence="The ping button checks that syncs respond.",
        claim_id="CLM-105",
    ),
    LinkedFact(
        code="PROD-UI-F-0103",
        surface="UI",
        path="products/sample_product/frontend/PongBanner.tsx",
        symbol="PongBanner",
        source='export function PongBanner(): JSX.Element {\n    return <div data-event="sync_pong" />\n}\n',
        quote='return <div data-event="sync_pong" />',
        summary="Answers a sync ping with a pong.",
        ports=(("event", "handle", "sync_ping"), ("event", "emit", "sync_pong")),
        page=PONG_PAGE,
        title="Pong",
        sentence="The pong banner answers each ping.",
        claim_id="CLM-106",
    ),
)


def _add_billing_reader(ws: SampleWorkspace) -> None:
    """Make `BIL-API-F-0001` read the store key `PROD-API-F-0002` writes, with one billing claim on a billing page."""
    billing_shard = ws.facts_dir / "facts" / "billing" / "api.jsonl"
    rows = [json.loads(line) for line in billing_shard.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
        if row["fact_code"] == "BIL-API-F-0001":
            row.update({"port_kind": "store", "port_dir": "read", "port_key": "config:MAX_BATCH_BYTES"})
    billing_shard.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    meter = ws.source_dir / "src/billing/meter.rs"
    meter.parent.mkdir(parents=True, exist_ok=True)
    meter.write_text("pub fn record_batch_units() {}\n", encoding="utf-8")

    frontmatter = "---\ntitle: Metering\n---"
    page_path = ws.docs_dir / BILLING_PAGE
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text(f"{frontmatter}\n\n{BILLING_SENTENCE}\n", encoding="utf-8")
    docsmap = {
        "tool": "billing",
        "pins": {"app": "base0001", "docs": "docs0001"},
        "totals": {
            "fresh": 1,
            "prose-backed": 0,
            "stale": 0,
            "contradicted": 0,
            "structural": 1,
            "unverified": 0,
            "unbound": 0,
        },
        "pages": [
            {
                "page": "/docs/billing/metering",
                "source": BILLING_PAGE,
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id="billing/metering#p0",
                        claim_codes=[],
                        line=1,
                        end_line=3,
                        text=frontmatter,
                        state="structural",
                        kind="frontmatter",
                    ),
                    make_piece(
                        piece_id="billing/metering#p1",
                        claim_codes=["CLM-201"],
                        line=5,
                        end_line=5,
                        text=BILLING_SENTENCE,
                        facts=["BIL-API-F-0001"],
                    ),
                ],
            }
        ],
        "findings": [],
    }
    (ws.facts_dir / "data" / "billing.docsmap.json").write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")


def extend_linked_workspace(ws: SampleWorkspace) -> SampleWorkspace:
    """Add `LINKED_FACTS`, each with one claim on its own page, and give `PROD-API-F-0002` a store write port."""
    shards = ws.facts_dir / "facts" / PRODUCT

    api_rows = [json.loads(line) for line in (shards / "api.jsonl").read_text(encoding="utf-8").splitlines()]
    for row in api_rows:
        if row["fact_code"] == "PROD-API-F-0002":
            row.update({"port_kind": "store", "port_dir": "write", "port_key": "config:MAX_BATCH_BYTES"})
    (shards / "api.jsonl").write_text("\n".join(json.dumps(r) for r in api_rows) + "\n", encoding="utf-8")

    codes_path = ws.facts_dir / "data" / f"{PRODUCT}.codes.yml"
    codes = yaml.safe_load(codes_path.read_text(encoding="utf-8"))
    docsmap_path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    docsmap = json.loads(docsmap_path.read_text(encoding="utf-8"))
    fact_idx = 100

    for fact in LINKED_FACTS:
        target = ws.source_dir / fact.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(fact.source, encoding="utf-8")

        rows = []
        for kind, direction, key in fact.ports or (("", "", ""),):
            fact_idx += 1
            rows.append(
                make_fact_row(
                    fact_idx=fact_idx,
                    fact_code=fact.code,
                    path=fact.path,
                    symbol=fact.symbol,
                    surface=fact.surface,
                    claim=fact.summary,
                    quote=fact.quote,
                    slice_text=fact.source,
                    end_line=len(fact.source.splitlines()),
                    port_kind=kind,
                    port_dir=direction,
                    port_key=key,
                )
            )
        with (shards / f"{fact.surface.lower()}.jsonl").open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(r) + "\n" for r in rows))
        codes["leaves"][fact.code] = str(rows[0]["leaf_key"])
        codes["leafTitles"][fact.code] = fact.summary

        slug = fact.page.removeprefix("contents/docs/sample-product/").removesuffix(".mdx")
        frontmatter = f"---\ntitle: {fact.title}\n---"
        (ws.docs_dir / fact.page).write_text(f"{frontmatter}\n\n{fact.sentence}\n", encoding="utf-8")
        docsmap["pages"].append(
            {
                "page": f"/docs/sample-product/{slug}",
                "source": fact.page,
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id=f"sample-product/{slug}#p0",
                        claim_codes=[],
                        line=1,
                        end_line=3,
                        text=frontmatter,
                        state="structural",
                        kind="frontmatter",
                    ),
                    make_piece(
                        piece_id=f"sample-product/{slug}#p1",
                        claim_codes=[fact.claim_id],
                        line=5,
                        end_line=5,
                        text=fact.sentence,
                        facts=[fact.code],
                    ),
                ],
            }
        )
        docsmap["totals"]["fresh"] += 1
        docsmap["totals"]["structural"] += 1

    codes_path.write_text(yaml.safe_dump(codes, sort_keys=False), encoding="utf-8")
    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")
    _add_billing_reader(ws)
    _git(ws.docs_dir, "add", "-A")
    _git(ws.docs_dir, "commit", "-q", "--amend", "--no-edit")
    return with_env(ws, {"FACTS_DOCS_BASE": _git(ws.docs_dir, "rev-parse", "HEAD")})


def extend_procedure_workspace(ws: SampleWorkspace) -> SampleWorkspace:
    """Add outline procedures, use cases, and guide pages committed in docs base for procedure-graph tests."""
    outline_dir = ws.facts_dir / "outline" / PRODUCT

    tool_path = outline_dir / "tool.yml"
    tool_yml = yaml.safe_load(tool_path.read_text(encoding="utf-8"))
    tool_yml["chapters"] = [*tool_yml.get("chapters", []), "ch-01-batching"]
    tool_yml["use_cases"] = [
        {
            "code": "UC-1",
            "key": "uc-batch-ingestion",
            "goal": "Configure batch ingestion payload limits.",
            "home": "sec-getting-started",
            "path": ["sec-getting-started", "sec-batch-limits"],
            "live_doc_pages": ["/docs/sample-product/guides/batching", "/docs/sample-product/overview"],
        },
        {
            "code": "UC-99",
            "key": "uc-unrelated-validation",
            "goal": "Validate individual batch items.",
            "home": "sec-unrelated",
            "path": ["sec-unrelated"],
            "live_doc_pages": ["/docs/sample-product/guides/unrelated"],
        },
    ]
    tool_path.write_text(yaml.safe_dump(tool_yml, sort_keys=False), encoding="utf-8")

    batching_chapter = {
        "key": "ch-01-batching",
        "code": "PROD-1",
        "title": "Batching",
        "sections": [
            {
                "key": "sec-batch-limits",
                "code": "PROD-1.1",
                "title": "Batch limits",
                "refs": [],
                "procedures": [
                    {
                        "code": "PROD-API-PR-01",
                        "id": "api-configure-batch-limits",
                        "goal": "Configure batch payload size limits.",
                        "entry": "API",
                        "steps": [
                            {
                                "text": "Check the configured batch payload limit.",
                                "facts": ["PROD-API-F-0002"],
                            }
                        ],
                        "facts": ["PROD-API-F-0002"],
                    },
                    {
                        "code": "PROD-API-PR-02",
                        "id": "api-validate-batch-cap",
                        "goal": "Validate incoming payloads against the batch size limit.",
                        "entry": "API",
                        "steps": [
                            {
                                "text": "Reject payloads exceeding the configured batch byte limit.",
                                "facts": ["PROD-API-F-0002"],
                            }
                        ],
                        "facts": ["PROD-API-F-0002"],
                    },
                ],
            },
            {
                "key": "sec-unrelated",
                "code": "PROD-1.2",
                "title": "Unrelated validation",
                "refs": [],
                "procedures": [
                    {
                        "code": "PROD-API-PR-99",
                        "id": "api-validate-batch-items",
                        "goal": "Validate individual batch item properties.",
                        "entry": "API",
                        "steps": [
                            {
                                "text": "Validate $batch_item properties before ingestion.",
                                "facts": ["PROD-API-F-0001"],
                            }
                        ],
                        "facts": ["PROD-API-F-0001"],
                    }
                ],
            },
        ],
    }
    (outline_dir / "ch-01-batching.yml").write_text(yaml.safe_dump(batching_chapter, sort_keys=False), encoding="utf-8")

    codes_path = ws.facts_dir / "data" / f"{PRODUCT}.codes.yml"
    codes = yaml.safe_load(codes_path.read_text(encoding="utf-8"))
    codes["live"].update({"PROD-1": "ch-01-batching", "PROD-1.1": "sec-batch-limits", "PROD-1.2": "sec-unrelated"})
    codes["titles"].update({"PROD-1": "Batching", "PROD-1.1": "Batch limits", "PROD-1.2": "Unrelated validation"})
    codes["slugs"]["PROD-1"] = "batching"
    codes_path.write_text(yaml.safe_dump(codes, sort_keys=False), encoding="utf-8")

    docsmap_path = ws.facts_dir / "data" / f"{PRODUCT}.docsmap.json"
    docsmap = json.loads(docsmap_path.read_text(encoding="utf-8"))
    guide_specs = (
        (
            BATCHING_GUIDE_PAGE,
            "/docs/sample-product/guides/batching",
            "guides/batching",
            "Batching guide",
            "CLM-120",
            "Batch sessions group items by `$session_key` during execution.",
        ),
        (
            UNRELATED_GUIDE_PAGE,
            "/docs/sample-product/guides/unrelated",
            "guides/unrelated",
            "Unrelated guide",
            "CLM-121",
            "Query runners inspect `$session_key` values per batch.",
        ),
    )
    for rel_path, page_url, slug, title, claim_id, sentence in guide_specs:
        frontmatter = f"---\ntitle: {title}\n---"
        target = ws.docs_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{frontmatter}\n\n{sentence}\n", encoding="utf-8")
        docsmap["pages"].append(
            {
                "page": page_url,
                "source": rel_path,
                "live": True,
                "groups": [],
                "pieces": [
                    make_piece(
                        piece_id=f"sample-product/{slug}#p0",
                        claim_codes=[],
                        line=1,
                        end_line=3,
                        text=frontmatter,
                        state="structural",
                        kind="frontmatter",
                    ),
                    make_piece(
                        piece_id=f"sample-product/{slug}#p1",
                        claim_codes=[claim_id],
                        line=5,
                        end_line=5,
                        text=sentence,
                        facts=["PROD-API-F-0003"],
                    ),
                ],
            }
        )
        docsmap["totals"]["fresh"] += 1
        docsmap["totals"]["structural"] += 1

    docsmap_path.write_text(json.dumps(docsmap, indent=2) + "\n", encoding="utf-8")
    _git(ws.docs_dir, "add", "-A")
    _git(ws.docs_dir, "commit", "-q", "--amend", "--no-edit")
    return with_env(ws, {"FACTS_DOCS_BASE": _git(ws.docs_dir, "rev-parse", "HEAD")})
