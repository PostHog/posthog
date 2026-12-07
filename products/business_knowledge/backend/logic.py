"""
Business logic for business_knowledge.

All ORM access, chunking, quota enforcement, and search queries.
"""

import re
import time
import uuid
import asyncio
import datetime
import contextlib
from collections import defaultdict
from dataclasses import dataclass
from functools import reduce
from itertools import batched, zip_longest
from operator import or_
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
from django.db import (
    connection as db_connection,
    transaction,
)
from django.db.models import (
    BigIntegerField,
    Count,
    DateTimeField,
    Exists,
    F,
    Func,
    IntegerField,
    Max,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Substr
from django.utils import timezone

import httpx
import structlog
from redis.exceptions import LockError

from posthog.api.embedding_worker import EmbeddingResponse, async_generate_embedding, generate_embedding
from posthog.dataclasses import frozen
from posthog.helpers.full_text_search import process_query
from posthog.llm.gateway_client import build_anthropic_client, team_distinct_id
from posthog.models.scoping import team_scope, with_team_scope
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team.team import Team
from posthog.redis import get_client
from posthog.security.url_validation import is_url_allowed
from posthog.sync import database_sync_to_async
from posthog.uuidt import uuid7

from . import billing, crawl, discover, file_parse, html_parse, llm_telemetry, notion, source_credentials, url_fetch
from .constants import (
    BK_DRILLDOWN_DEFAULT_RADIUS,
    BK_DRILLDOWN_MAX_RADIUS,
    BK_EMBEDDING_DOCUMENT_TYPE,
    BK_EMBEDDING_MODEL,
    BK_EMBEDDING_PRODUCT,
    BK_LIBRARY_SEMANTIC_DOCUMENT_CAP,
    BK_LIBRARY_SEMANTIC_UNFILTERED_LIMIT,
    BK_QUERY_EMBEDDING_TIMEOUT,
    BK_RERANK_MAX_RETRIES,
    BK_RERANK_MODEL,
    BK_RERANK_SNIPPET_CHARS,
    BK_RERANK_TIMEOUT,
    BK_RRF_K,
    BK_RRF_SCORE_FLOOR,
    BK_SEARCH_MAX_LIMIT,
    BK_SEMANTIC_DISTANCE_CUTOFF,
    BK_SEMANTIC_OVERFETCH,
    CHUNK_HARD_MAX_CHARS,
    CHUNK_TARGET_CHARS,
    CLASSIFY_MAX_ATTEMPTS,
    CLASSIFY_MAX_TOTAL_CHARS,
    CRAWL_HARD_MAX_DEPTH,
    CRAWL_WRITE_BATCH_SIZE,
    DEFAULT_CRAWL_MAX_DEPTH,
    DEFAULT_MAX_PAGES,
    EMBEDDING_STABLE_TS_MAX_AGE,
    EMBEDDING_TTL_REFRESH_WINDOW,
    MAX_ALWAYS_ON_CONTEXT_CHARS,
    MAX_CHUNKS_PER_TEAM,
    MAX_LEARNED_SOURCES_PER_TEAM,
    MAX_PARSED_FILE_TEXT_BYTES,
    MAX_SOURCES_PER_TEAM,
    MAX_TEXT_SIZE_BYTES,
    MAX_URLS_PER_SOURCE,
    NOTION_MAX_LISTED_PAGES,
    NOTION_MAX_PAGE_RESPONSE_BYTES,
    NOTION_MAX_PAGES,
    NOTION_SOURCE_URL,
    NOTION_SYNC_TIME_BUDGET,
    PENDING_EMBEDDING_SCAN_CAP,
    RECONCILE_EMBEDDING_GRACE,
    RECONCILE_EMBEDDING_SCAN_CAP,
    REEMIT_EMBEDDING_SCAN_CAP,
    TRIAL_MAX_CHUNKS,
    TRIAL_QUIET_PERIOD,
)
from .libraries import file_new_learned_source
from .llm_telemetry import (  # re-exported for other products
    RetrievalTrace,
    stable_trace_id as stable_trace_id,
)
from .models import (
    REFRESH_INTERVAL_TIMEDELTAS,
    AddedBy,
    CrawlMode,
    GapStatus,
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeGapSuggestion,
    KnowledgeLibrarySource,
    KnowledgeRunCitation,
    KnowledgeSource,
    RefreshInterval,
    SafetyVerdict,
    SourceStatus,
    SourceType,
)
from .models.constants import RefreshStatus, SearchMatch
from .url_fetch import sha256_of

logger = structlog.get_logger(__name__)

GENERATED_KNOWLEDGE_ORIGIN = "support_ticket"
GENERATED_SOURCE_DISABLED_MESSAGE = "Generated source is disabled."
SUPERSEDED_SOURCE_MESSAGE = "This source was replaced by a newer answer from a later support ticket."
EVIDENCE_REVISION_AT_KEY = "evidence_revision_at"
GENERATED_SOURCE_MULTIPLE_DOCUMENTS_MESSAGE = (
    "This learned source has more than one document, so it cannot be edited. "
    "Delete it, then let PostHog learn from the ticket again."
)
MAX_ANALYSIS_VERSION_LENGTH = 128
MAX_PROVIDER_LENGTH = 64
MAX_GENERATED_DOCUMENT_TITLE_LENGTH = 512
MAX_GENERATED_SOURCE_NAME_LENGTH = 255

# Deterministic namespace for chunk uuid5. Rolling this breaks id stability
# across data — so don't. Generated once via uuid.uuid4() and frozen.
_CHUNK_NAMESPACE = UUID("4b7b0b50-5e2f-4a9f-8a8b-8b8d5f6f4a3e")


class QuotaExceededError(Exception):
    """Raised when creating the source would exceed a per-team cap."""


class LearnedSourceCapReached(QuotaExceededError):
    """Raised when a team already has MAX_LEARNED_SOURCES_PER_TEAM generated sources."""


class TextTooLargeError(Exception):
    """Raw text exceeds MAX_TEXT_SIZE_BYTES."""


class InvalidUrlError(Exception):
    """URL failed SSRF or basic validation. Message is user-safe."""


class UrlFetchFailedError(Exception):
    """Fetch or parse failed. Message is user-safe (never includes server detail)."""


class InvalidNotionTokenError(Exception):
    """Notion refused the token. The message is safe to show to the user."""


class SourceBusyError(Exception):
    """A refresh is already running for this source."""


class SourceClaimLostError(Exception):
    """The run's PROCESSING claim was released or taken over, so it must not write."""


class GeneratedSourceReadOnlyError(Exception):
    """A system-managed source cannot be changed through user mutation paths."""


class InvalidGeneratedKnowledgeDocument(ValueError):
    """The generated document violates the internal write contract."""


class GeneratedSourceHasMultipleDocuments(Exception):
    """A learned source with several documents cannot be edited in place."""


@frozen
class CreateGeneratedKnowledgeDocument:
    team_id: int
    # The product that supplied the evidence, e.g. "conversations". Part of the document identity.
    provider: str
    ticket_id: UUID
    ticket_number: int
    # The environment team the ticket lives in; the document row itself is stored on the canonical team.
    source_team_id: int
    resolution_comment_id: UUID
    analysis_version: str
    title: str
    content: str
    # When the reply this answer comes from was last edited. Recency compares two of these.
    evidence_revision_at: datetime.datetime


@frozen
class GeneratedKnowledgeDocument:
    id: UUID
    source_id: UUID
    created: bool


@frozen
class _ValidatedGeneratedDocumentInput:
    provider: str
    analysis_version: str
    title: str
    content: str


@frozen
class _LearnedSourceCreateStatus:
    status: SourceStatus
    error_message: str


# After "already_superseded" or "source_has_other_documents" the caller must drop its replacement,
# or search keeps two answers to the same question.
SupersessionOutcome = Literal[
    "applied",
    "already_superseded",
    "source_has_other_documents",
    "source_not_generated",
    # The caller writes its new answer for these two: "same_source" means the answer it publishes
    # already lives in the conflicting source, and "nothing_to_supersede" means the older source is
    # gone, so neither leaves a second answer in search.
    "same_source",
    "nothing_to_supersede",
]


@frozen
class UrlSourceUpdate:
    source: KnowledgeSource
    is_refresh_claimed: bool


@frozen
class KnowledgeSourceSupersession:
    outcome: SupersessionOutcome
    previous_ticket_number: int | None = None

    @property
    def applied(self) -> bool:
        return self.outcome == "applied"


class EmptyContentError(Exception):
    """Remote returned nothing usable after parsing."""


@dataclass(frozen=True)
class _Chunk:
    heading_path: str
    ordinal: int
    content: str


# --- Chunker -----------------------------------------------------------------


def chunk_text(text: str) -> list[_Chunk]:
    """
    Paragraph-aware chunker.

    Strategy:
    - Split on blank lines (paragraph boundary).
    - Greedily pack paragraphs into buckets up to CHUNK_TARGET_CHARS.
    - If a single paragraph blows past CHUNK_HARD_MAX_CHARS, split it on
      whitespace near the boundary (best-effort, no sentence tokenizer —
      we stay dependency-free on purpose).

    No overlap between chunks. Agent search reads neighbors via ordinal
    ± 1 when it wants wider context; overlap would just bloat storage.
    """

    paragraphs = [p.strip() for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    buckets: list[str] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if current:
            buckets.append(current)
            current = ""

    for paragraph in paragraphs:
        # Hard-split any mega paragraph before we try to pack it.
        # Walk indexes. Slicing off the tail copies the rest of the paragraph,
        # which is quadratic on a file with no spaces.
        start = 0
        length = len(paragraph)
        while length - start > CHUNK_HARD_MAX_CHARS:
            cut = paragraph.rfind(" ", start, start + CHUNK_HARD_MAX_CHARS)
            if cut <= start:
                cut = start + CHUNK_HARD_MAX_CHARS
            head = paragraph[start:cut].rstrip()
            if current:
                flush()
            buckets.append(head)
            start = cut
            while start < length and paragraph[start].isspace():
                start += 1
        paragraph = paragraph[start:]
        if not paragraph:
            continue

        if not current:
            current = paragraph
        elif len(current) + len(paragraph) + 2 <= CHUNK_TARGET_CHARS:
            current = f"{current}\n\n{paragraph}"
        else:
            flush()
            current = paragraph

    flush()

    return [_Chunk(heading_path="", ordinal=i, content=c) for i, c in enumerate(buckets)]


def _chunk_id(source_id: UUID, document_stable_id: str, heading_path: str, ordinal: int) -> UUID:
    # `source_id` is in the namespace so two URL-backed sources that happen to
    # crawl the same URL don't collide on chunk UUIDs (document.stable_id == url
    # for URL sources). Text sources already have a uuid4 `stable_id`, but
    # including source_id here keeps the rule uniform.
    return uuid.uuid5(_CHUNK_NAMESPACE, f"{source_id}|{document_stable_id}|{heading_path}|{ordinal}")


# Postgres rejects a statement with more than 65535 parameters. Each chunk row
# binds every column, so one INSERT of a long file exceeds that.
_CHUNK_INSERT_BATCH = 500


def _bulk_create_chunks(
    *,
    source: KnowledgeSource,
    document: KnowledgeDocument,
    team_id: int,
    chunks: list[_Chunk],
) -> None:
    created = KnowledgeChunk.objects.bulk_create(
        [
            KnowledgeChunk(
                id=_chunk_id(source.id, document.stable_id, c.heading_path, c.ordinal),
                team_id=team_id,
                source=source,
                document=document,
                heading_path=c.heading_path,
                ordinal=c.ordinal,
                content=c.content,
                char_count=len(c.content),
            )
            for c in chunks
        ],
        batch_size=_CHUNK_INSERT_BATCH,
    )
    # Populate the FTS vector here (the single chunk-creation choke point) so it
    # stays correct everywhere — including the test schema, which is built from
    # model state with migrations disabled and so would never run a DB trigger.
    # Computed in Postgres via `to_tsvector('english', content)`.
    if created:
        KnowledgeChunk.objects.filter(team_id=team_id, id__in=[c.id for c in created]).update(
            content_search_vector=SearchVector("content", config="english")
        )
    # The one place chunks are written, so every ingest path is metered here.
    billing.record_chunks_ingested(
        team_id=team_id,
        quantity=len(created),
        surface="generated" if source.is_generated else source.source_type,
        source_id=source.id,
        document_id=document.id,
    )


# --- Quota enforcement -------------------------------------------------------


def _count_sources(team_id: int) -> int:
    return KnowledgeSource.objects.filter(team_id=team_id, is_generated=False).count()


def _count_learned_sources(team_id: int) -> int:
    return KnowledgeSource.objects.filter(team_id=team_id, is_generated=True).count()


def _ensure_user_managed_source(source: KnowledgeSource) -> None:
    if source.is_generated:
        raise GeneratedSourceReadOnlyError("Generated sources are managed by PostHog.")


def _ensure_editable_text_source(source: KnowledgeSource) -> None:
    if source.is_generated and source.source_type != SourceType.TEXT:
        raise GeneratedSourceReadOnlyError("Generated sources are managed by PostHog.")


def _require_single_generated_document(*, team_id: int, source_id: UUID) -> KnowledgeDocument:
    documents = list(KnowledgeDocument.objects.filter(team_id=team_id, source_id=source_id).order_by("created_at")[:2])
    if not documents:
        raise InvalidGeneratedKnowledgeDocument("generated source is missing its document")
    if len(documents) > 1:
        # Saving into the first row would drop the other documents from search.
        raise GeneratedSourceHasMultipleDocuments()
    return documents[0]


def _is_generated_source_disabled(source: KnowledgeSource) -> bool:
    return source.is_generated and source.error_message == GENERATED_SOURCE_DISABLED_MESSAGE


def _is_superseded_source(source: KnowledgeSource) -> bool:
    return source.error_message == SUPERSEDED_SOURCE_MESSAGE


def _is_source_kept_out_of_search(source: KnowledgeSource) -> bool:
    return _is_generated_source_disabled(source) or _is_superseded_source(source)


# Advisory-lock namespace so we don't collide with other lock users.
# pg_advisory_xact_lock takes a bigint; we combine a fixed namespace
# with team_id to get a unique key per team.
_ADVISORY_LOCK_NAMESPACE = 0x424B  # "BK" for business_knowledge


def _acquire_source_quota_lock(team_id: int) -> None:
    """
    Acquire a transaction-scoped Postgres advisory lock keyed on team_id.

    Must be called inside ``transaction.atomic()``. The lock is released
    automatically when the transaction commits or rolls back.

    This serializes concurrent source-create transactions for the same
    team, closing the READ COMMITTED phantom-read window that lets two
    concurrent creates both see ``count=499`` and both insert.
    """
    lock_id = (_ADVISORY_LOCK_NAMESPACE << 32) | (team_id & 0xFFFFFFFF)
    with db_connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _check_source_quota_locked(team_id: int, *, reject_if_processing: bool = False) -> None:
    """
    Acquire the advisory lock, then check the source count.
    Must be inside a transaction.

    When *reject_if_processing* is True, also enforces the per-team
    concurrency invariant (at most one PROCESSING source) under the
    same lock — closing the TOCTOU window between concurrent creates.

    Stale PROCESSING rows (older than ``_PROCESSING_STALENESS_MINUTES``)
    are auto-recovered to ERROR before the check so a crashed request
    doesn't permanently block new creates.
    """
    _acquire_source_quota_lock(team_id)
    if reject_if_processing:
        stale_cutoff = timezone.now() - datetime.timedelta(minutes=_PROCESSING_STALENESS_MINUTES)
        KnowledgeSource.objects.filter(
            team_id=team_id,
            status=SourceStatus.PROCESSING,
            updated_at__lt=stale_cutoff,
        ).update(
            status=SourceStatus.ERROR,
            error_message="Processing timed out. You can retry via refresh.",
        )
        if KnowledgeSource.objects.filter(team_id=team_id, status=SourceStatus.PROCESSING).exists():
            raise SourceBusyError("Another knowledge source is already being processed for this project.")
    if _count_sources(team_id) >= MAX_SOURCES_PER_TEAM:
        raise QuotaExceededError(f"Team already has {MAX_SOURCES_PER_TEAM} knowledge sources.")


def _count_chunks(team_id: int) -> int:
    return KnowledgeChunk.objects.filter(team_id=team_id).count()


@with_team_scope(canonical=True)
def check_text_source_quota(team_id: int, text: str) -> None:
    if len(text.encode("utf-8")) > MAX_TEXT_SIZE_BYTES:
        raise TextTooLargeError(f"Text exceeds {MAX_TEXT_SIZE_BYTES} bytes. Split it into multiple sources.")
    if _count_sources(team_id) >= MAX_SOURCES_PER_TEAM:
        raise QuotaExceededError(f"Team already has {MAX_SOURCES_PER_TEAM} knowledge sources.")
    # We can't know exact chunk count before chunking, but we can cheaply
    # estimate and fail fast. The strict check happens post-chunk inside the
    # transaction.
    estimated_chunks = max(1, len(text) // CHUNK_TARGET_CHARS)
    if _count_chunks(team_id) + estimated_chunks > MAX_CHUNKS_PER_TEAM:
        raise QuotaExceededError(f"Team already near the {MAX_CHUNKS_PER_TEAM} chunk cap.")


# --- Queries -----------------------------------------------------------------


def _document_count_subquery() -> Coalesce:
    count = (
        KnowledgeDocument.objects.filter(
            team_id=OuterRef("team_id"),
            source_id=OuterRef("pk"),
        )
        .order_by()
        .values("source_id")
        .annotate(total=Count("id"))
        .values("total")[:1]
    )
    return Coalesce(Subquery(count, output_field=IntegerField()), Value(0))


def _chunk_count_subquery() -> Coalesce:
    count = (
        KnowledgeChunk.objects.filter(
            team_id=OuterRef("team_id"),
            source_id=OuterRef("pk"),
        )
        .order_by()
        .values("source_id")
        .annotate(total=Count("id"))
        .values("total")[:1]
    )
    return Coalesce(Subquery(count, output_field=IntegerField()), Value(0))


def _unsafe_documents_subquery() -> Exists:
    return Exists(
        KnowledgeDocument.objects.filter(
            source_id=OuterRef("pk"),
            safety_verdict=SafetyVerdict.UNSAFE,
            tombstoned_at__isnull=True,
        )
    )


def _pending_embedding_documents_subquery() -> Exists:
    """
    Live docs that are still on their way into the semantic index: either
    awaiting safety classification (with retries left — docs past the attempt
    cap stay excluded forever, so they're not "pending"), or already SAFE with
    chunks but not yet produced to the embedding pipeline. Mirrors the
    eligibility rules of `_embeddable_documents_qs` so the API never reports
    "pending" for a doc the coordinator will never pick up.
    """
    has_chunks = Exists(KnowledgeChunk.objects.filter(document_id=OuterRef("pk")))
    return Exists(
        KnowledgeDocument.objects.filter(source_id=OuterRef("pk"), tombstoned_at__isnull=True).filter(
            Q(safety_verdict=SafetyVerdict.UNKNOWN, classification_attempts__lt=CLASSIFY_MAX_ATTEMPTS)
            | (Q(safety_verdict=SafetyVerdict.SAFE, embeddings_emitted_at__isnull=True) & Q(has_chunks))
        )
    )


def has_pending_embeddings(source_id: UUID) -> bool:
    """Standalone DB check — same logic as the annotation subquery."""
    return (
        KnowledgeDocument.objects.filter(
            source_id=source_id,
            tombstoned_at__isnull=True,
        )
        .filter(
            Q(safety_verdict=SafetyVerdict.UNKNOWN, classification_attempts__lt=CLASSIFY_MAX_ATTEMPTS)
            | Q(
                safety_verdict=SafetyVerdict.SAFE,
                embeddings_emitted_at__isnull=True,
                chunks__isnull=False,
            )
        )
        .exists()
    )


def _first_learned_document_qs() -> QuerySet[KnowledgeDocument]:
    return KnowledgeDocument.objects.filter(
        source_id=OuterRef("pk"),
        team_id=OuterRef("team_id"),
        metadata__origin=GENERATED_KNOWLEDGE_ORIGIN,
    )


def _learned_ticket_number_subquery() -> Subquery:
    return Subquery(
        _first_learned_document_qs()
        .annotate(_ticket_number=Cast(KeyTextTransform("ticket_number", "metadata"), IntegerField()))
        .order_by("created_at")
        .values("_ticket_number")[:1],
        output_field=IntegerField(),
    )


def _learned_source_team_id_subquery() -> Subquery:
    return Subquery(
        _first_learned_document_qs()
        .annotate(_source_team_id=Cast(KeyTextTransform("source_team_id", "metadata"), IntegerField()))
        .order_by("created_at")
        .values("_source_team_id")[:1],
        output_field=IntegerField(),
    )


def _source_list_annotations() -> dict[str, object]:
    return {
        "_document_count": _document_count_subquery(),
        "_chunk_count": _chunk_count_subquery(),
        "_has_unsafe_documents": _unsafe_documents_subquery(),
        "_has_pending_embeddings": _pending_embedding_documents_subquery(),
        "_ai_processing_approved": F("team__organization__is_ai_data_processing_approved"),
        "_learned_ticket_number": _learned_ticket_number_subquery(),
        "_learned_source_team_id": _learned_source_team_id_subquery(),
        "_library_ids": _library_ids_subquery(),
    }


def _source_citation_annotations() -> dict[str, object]:
    """Citation totals for one source. The list reads them for a page of sources in one query instead."""
    return {
        "_cited_run_count": _cited_run_count_subquery(),
        "_last_cited_at": _last_cited_at_subquery(),
    }


def _source_citations_qs() -> QuerySet[KnowledgeRunCitation]:
    return KnowledgeRunCitation.objects.filter(source_id=OuterRef("pk"), team_id=OuterRef("team_id"))


def _cited_run_count_subquery() -> Coalesce:
    return Coalesce(
        Subquery(
            _source_citations_qs()
            .order_by()
            .values("source_id")
            .annotate(_runs=Count("run_id", distinct=True))
            .values("_runs")[:1],
            output_field=IntegerField(),
        ),
        Value(0),
    )


def _last_cited_at_subquery() -> Subquery:
    return Subquery(
        _source_citations_qs().order_by("-created_at").values("created_at")[:1],
        output_field=DateTimeField(),
    )


def _library_ids_subquery() -> Subquery:
    return Subquery(
        KnowledgeLibrarySource.objects.filter(source_id=OuterRef("pk"))
        .values("source_id")
        .annotate(_ids=ArrayAgg("library_id", order_by="library_id"))
        .values("_ids")[:1]
    )


@with_team_scope(canonical=True)
def list_for_team(
    team_id: int,
    *,
    search: str | None = None,
    source_type: str | None = None,
    added_by: str | None = None,
    library_id: UUID | None = None,
    unfiled: bool = False,
) -> list[KnowledgeSource]:
    # Annotate counts in one round-trip so the serializer doesn't N+1.
    queryset = KnowledgeSource.objects.filter(team_id=team_id)
    if library_id is not None:
        queryset = queryset.filter(library_links__library_id=library_id)
    elif unfiled:
        queryset = queryset.filter(library_links__isnull=True)
    if source_type:
        queryset = queryset.filter(source_type=source_type)
    if added_by == AddedBy.HUMAN:
        queryset = queryset.filter(is_generated=False)
    elif added_by == AddedBy.LEARNED:
        queryset = queryset.filter(is_generated=True)
    if search:
        term = search.strip()
        if term:
            queryset = queryset.filter(Q(name__icontains=term) | Q(source_url__icontains=term))
    # `id` breaks created_at ties so paging over the list can't skip or repeat a source.
    return list(queryset.annotate(**_source_list_annotations()).order_by("-created_at", "id"))


def has_sources(team_id: int) -> bool:
    canonical_team_id = resolve_effective_team_id(team_id)
    with team_scope(canonical_team_id, canonical=True):
        return KnowledgeSource.objects.filter(team_id=canonical_team_id).exists()


@with_team_scope(canonical=True)
def get_for_team(source_id: UUID, team_id: int) -> KnowledgeSource | None:
    try:
        return KnowledgeSource.objects.annotate(**_source_list_annotations(), **_source_citation_annotations()).get(
            id=source_id, team_id=team_id
        )
    except KnowledgeSource.DoesNotExist:
        return None


@with_team_scope(canonical=True)
def list_live_documents_for_source(source_id: UUID, team_id: int) -> list[KnowledgeDocument] | None:
    if not KnowledgeSource.objects.filter(id=source_id, team_id=team_id).exists():
        return None
    return list(
        KnowledgeDocument.objects.filter(
            team_id=team_id,
            source_id=source_id,
            tombstoned_at__isnull=True,
        )
        .only("id", "url", "title", "safety_verdict")
        .order_by("url", "id")
    )


@with_team_scope(canonical=True)
def get_source_text_for_team(source_id: UUID, team_id: int) -> str | None:
    """Return concatenated document text for the source editor."""

    try:
        source = KnowledgeSource.objects.only("is_generated", "source_type").get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None
    _ensure_editable_text_source(source)
    if source.is_generated:
        return _require_single_generated_document(team_id=team_id, source_id=source_id).content
    documents = KnowledgeDocument.objects.filter(team_id=team_id, source_id=source_id).order_by("created_at")
    return "\n\n".join(d.content for d in documents)


def _validate_generated_document_input(
    document_input: CreateGeneratedKnowledgeDocument,
) -> _ValidatedGeneratedDocumentInput:
    provider = document_input.provider.strip()
    analysis_version = document_input.analysis_version.strip()
    title = document_input.title.strip()
    content = document_input.content

    if not provider or len(provider) > MAX_PROVIDER_LENGTH:
        raise InvalidGeneratedKnowledgeDocument("provider is invalid")
    if re.fullmatch(r"[a-z0-9_-]+", provider) is None:
        raise InvalidGeneratedKnowledgeDocument("provider is invalid")
    if document_input.ticket_number <= 0:
        raise InvalidGeneratedKnowledgeDocument("ticket_number is invalid")
    if document_input.source_team_id <= 0:
        raise InvalidGeneratedKnowledgeDocument("source_team_id is invalid")
    if not analysis_version or len(analysis_version) > MAX_ANALYSIS_VERSION_LENGTH:
        raise InvalidGeneratedKnowledgeDocument("analysis_version is invalid")
    if re.fullmatch(r"[A-Za-z0-9._-]+", analysis_version) is None:
        raise InvalidGeneratedKnowledgeDocument("analysis_version is invalid")
    if not title or len(title) > MAX_GENERATED_DOCUMENT_TITLE_LENGTH:
        raise InvalidGeneratedKnowledgeDocument("title is invalid")
    # Source.name is CharField(max_length=255). Keep the document title on the same
    # bound so the row name, editor, and citations stay in sync after the first save.
    title = title[:MAX_GENERATED_SOURCE_NAME_LENGTH]
    if not content.strip():
        raise InvalidGeneratedKnowledgeDocument("content is empty")
    if len(content.encode("utf-8")) > MAX_TEXT_SIZE_BYTES:
        raise InvalidGeneratedKnowledgeDocument("content is too large")

    combined_content = f"{title}\n{content}".lower()
    if any(
        identifier in combined_content
        for provenance_id in (document_input.ticket_id, document_input.resolution_comment_id)
        for identifier in (str(provenance_id).lower(), provenance_id.hex.lower())
    ):
        raise InvalidGeneratedKnowledgeDocument("provenance identifiers cannot appear in generated content")

    return _ValidatedGeneratedDocumentInput(
        provider=provider,
        analysis_version=analysis_version,
        title=title,
        content=content,
    )


def _learned_source_namespace(team_id: int) -> UUID:
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"team-{team_id}.learned-source.business-knowledge.posthog")


def _learned_source_id(team_id: int, stable_id: str) -> UUID:
    return uuid.uuid5(_learned_source_namespace(team_id), stable_id)


def _generated_stable_id(
    *,
    provider: str,
    ticket_id: UUID,
    resolution_comment_id: UUID,
    analysis_version: str,
) -> str:
    # stable_id is readable by anyone with business_knowledge:read (system table), so it must not
    # carry the raw ticket or comment ids; those need ticket:read and live in metadata only.
    identity = f"{GENERATED_KNOWLEDGE_ORIGIN}:{provider}:{ticket_id}:{resolution_comment_id}:{analysis_version}"
    return f"{GENERATED_KNOWLEDGE_ORIGIN}:{sha256_of(identity)}"


def learned_source_id_for(
    *,
    team_id: int,
    provider: str,
    ticket_id: UUID,
    resolution_comment_id: UUID,
    analysis_version: str,
) -> UUID:
    canonical_team_id = resolve_effective_team_id(team_id)
    return _learned_source_id(
        canonical_team_id,
        _generated_stable_id(
            provider=provider.strip(),
            ticket_id=ticket_id,
            resolution_comment_id=resolution_comment_id,
            analysis_version=analysis_version.strip(),
        ),
    )


def can_publish_learned_source(*, team_id: int, source_id: UUID) -> bool:
    canonical_team_id = resolve_effective_team_id(team_id)
    with team_scope(canonical_team_id, canonical=True):
        if KnowledgeSource.objects.filter(id=source_id, team_id=canonical_team_id).exists():
            return True
        return _count_learned_sources(canonical_team_id) < MAX_LEARNED_SOURCES_PER_TEAM


def _learned_source_status_for_create(team_id: int) -> _LearnedSourceCreateStatus:
    if KnowledgeSource.objects.filter(
        team_id=team_id,
        is_generated=True,
        error_message=GENERATED_SOURCE_DISABLED_MESSAGE,
    ).exists():
        return _LearnedSourceCreateStatus(status=SourceStatus.ERROR, error_message=GENERATED_SOURCE_DISABLED_MESSAGE)
    return _LearnedSourceCreateStatus(status=SourceStatus.READY, error_message="")


def set_generated_knowledge_source_ready(team_id: int, *, ready: bool) -> bool:
    canonical_team_id = resolve_effective_team_id(team_id)
    with team_scope(canonical_team_id, canonical=True):
        sources = KnowledgeSource.objects.filter(team_id=canonical_team_id, is_generated=True)
        if not sources.exists():
            return False
        now = timezone.now()
        # A superseded source keeps its own message either way, so turning learning back on
        # does not put a replaced answer into search.
        sources = sources.exclude(error_message=SUPERSEDED_SOURCE_MESSAGE)
        if ready:
            sources.update(status=SourceStatus.READY, error_message="", updated_at=now)
        else:
            sources.update(
                status=SourceStatus.ERROR,
                error_message=GENERATED_SOURCE_DISABLED_MESSAGE,
                updated_at=now,
            )
        return True


@with_team_scope(canonical=True)
def supersede_knowledge_source(
    *,
    team_id: int,
    source_id: UUID,
    document_id: UUID,
    superseded_by_ticket_id: UUID,
    superseded_by_ticket_number: int,
    superseded_by_source_id: UUID | None = None,
) -> KnowledgeSourceSupersession:
    """Soft-disable one learned source so search stops returning it. Content stays so the change can be reversed."""
    if superseded_by_source_id is not None and superseded_by_source_id == source_id:
        # A retry of the same reply resolves to the source it would replace.
        return KnowledgeSourceSupersession(outcome="same_source")

    with transaction.atomic():
        try:
            # The row lock serializes two replies that reach the same source, so only one replaces it.
            source = KnowledgeSource.objects.select_for_update().get(id=source_id, team_id=team_id)
        except KnowledgeSource.DoesNotExist:
            return KnowledgeSourceSupersession(outcome="nothing_to_supersede")

        if not source.is_generated:
            # Learning may retire what it wrote. Only a person may retire what a person wrote.
            return KnowledgeSourceSupersession(outcome="source_not_generated")

        documents = list(
            KnowledgeDocument.objects.filter(team_id=team_id, source_id=source_id).order_by("created_at")[:2]
        )
        if [existing.id for existing in documents] != [document_id]:
            # Disabling the source would take every other document in it out of search too.
            return KnowledgeSourceSupersession(outcome="source_has_other_documents")
        document = documents[0]
        raw_ticket_number = (document.metadata or {}).get("ticket_number")
        previous_ticket_number = raw_ticket_number if isinstance(raw_ticket_number, int) else None
        if _is_superseded_source(source):
            return KnowledgeSourceSupersession(
                outcome="already_superseded", previous_ticket_number=previous_ticket_number
            )

        provenance = {
            **(document.metadata or {}),
            "superseded_by_ticket_id": str(superseded_by_ticket_id),
            "superseded_by_ticket_number": superseded_by_ticket_number,
        }
        if superseded_by_source_id is not None:
            provenance["superseded_by_source_id"] = str(superseded_by_source_id)
        document.metadata = provenance
        document.save(update_fields=["metadata", "updated_at"])
        source.status = SourceStatus.ERROR
        source.error_message = SUPERSEDED_SOURCE_MESSAGE
        source.save(update_fields=["status", "error_message", "updated_at"])
    return KnowledgeSourceSupersession(outcome="applied", previous_ticket_number=previous_ticket_number)


@with_team_scope(canonical=True)
def get_knowledge_fact_recorded_at(*, team_id: int, document_id: UUID) -> datetime.datetime | None:
    """When the answer in this document was written, so two facts can be compared by age."""
    document = KnowledgeDocument.objects.filter(team_id=team_id, id=document_id).only("metadata", "created_at").first()
    if document is None:
        return None
    raw_recorded_at = (document.metadata or {}).get(EVIDENCE_REVISION_AT_KEY)
    if isinstance(raw_recorded_at, str):
        try:
            return datetime.datetime.fromisoformat(raw_recorded_at)
        except ValueError:
            pass
    return document.created_at


@transaction.atomic
def create_generated_knowledge_document(
    document_input: CreateGeneratedKnowledgeDocument,
) -> GeneratedKnowledgeDocument:
    canonical_team_id = resolve_effective_team_id(document_input.team_id)
    with team_scope(canonical_team_id, canonical=True):
        document, created = _create_generated_knowledge_document(
            document_input,
            team_id=canonical_team_id,
        )
    return GeneratedKnowledgeDocument(
        id=document.id,
        source_id=document.source_id,
        created=created,
    )


def _create_generated_knowledge_document(
    document_input: CreateGeneratedKnowledgeDocument,
    *,
    team_id: int,
) -> tuple[KnowledgeDocument, bool]:
    validated_input = _validate_generated_document_input(document_input)
    _acquire_source_quota_lock(team_id)

    stable_id = _generated_stable_id(
        provider=validated_input.provider,
        ticket_id=document_input.ticket_id,
        resolution_comment_id=document_input.resolution_comment_id,
        analysis_version=validated_input.analysis_version,
    )
    source_id = _learned_source_id(team_id, stable_id)
    source = KnowledgeSource.objects.filter(id=source_id, team_id=team_id).first()
    if source is None:
        if _count_learned_sources(team_id) >= MAX_LEARNED_SOURCES_PER_TEAM:
            raise LearnedSourceCapReached(f"Team already has {MAX_LEARNED_SOURCES_PER_TEAM} learned sources.")
        create_status = _learned_source_status_for_create(team_id)
        source = KnowledgeSource.objects.create(
            id=source_id,
            team_id=team_id,
            created_by_id=None,
            name=validated_input.title,
            source_type=SourceType.TEXT,
            is_generated=True,
            status=create_status.status,
            error_message=create_status.error_message,
        )
        # First insert only. A retry returns the existing document above, so a removed link stays removed.
        file_new_learned_source(team_id=team_id, source_id=source.id)
    elif not source.is_generated or source.source_type != SourceType.TEXT:
        raise InvalidGeneratedKnowledgeDocument("generated source identity is already in use")
    else:
        existing = KnowledgeDocument.objects.filter(team_id=team_id, source=source).order_by("created_at").first()
        if existing is not None:
            return existing, False

    document_id = uuid.uuid5(source.id, stable_id)
    document = KnowledgeDocument.objects.create(
        id=document_id,
        team_id=team_id,
        source=source,
        stable_id=stable_id,
        title=validated_input.title,
        content=validated_input.content,
        metadata={
            "source_type": SourceType.TEXT,
            "origin": GENERATED_KNOWLEDGE_ORIGIN,
            "provider": validated_input.provider,
            "ticket_id": str(document_input.ticket_id),
            "ticket_number": document_input.ticket_number,
            "source_team_id": document_input.source_team_id,
            "resolution_comment_id": str(document_input.resolution_comment_id),
            "analysis_version": validated_input.analysis_version,
            EVIDENCE_REVISION_AT_KEY: document_input.evidence_revision_at.isoformat(),
        },
        content_hash=sha256_of(validated_input.content),
        safety_verdict=SafetyVerdict.UNKNOWN,
    )

    chunks = chunk_text(validated_input.content)
    if _count_chunks(team_id) + len(chunks) > MAX_CHUNKS_PER_TEAM:
        raise QuotaExceededError("Generated content exceeds the remaining team chunk budget.")

    _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)
    return document, True


# --- Mutations ---------------------------------------------------------------


@with_team_scope(canonical=True)
@transaction.atomic
def create_text_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    text: str,
    always_include: bool = False,
) -> KnowledgeSource:
    """
    Create source + 1 document + N chunks synchronously.

    Inline, not Temporal. Text parsing is pure CPU and quick; adding a
    workflow for every text paste burns latency for zero gain.
    """

    check_text_source_quota(team_id, text)

    _check_source_quota_locked(team_id)
    source = KnowledgeSource.objects.create(
        team_id=team_id,
        created_by_id=created_by_id,
        name=name,
        source_type=SourceType.TEXT,
        status=SourceStatus.PROCESSING,
        always_include=always_include,
    )

    # One text source == one document. Stable_id is the document's own UUID,
    # which means re-saving the same text to a new source gets a fresh stable_id
    # (that's intentional — two sources with identical text are two logical
    # entries, not a dedup target).
    document_id = uuid.uuid4()
    document = KnowledgeDocument.objects.create(
        id=document_id,
        team_id=team_id,
        source=source,
        stable_id=str(document_id),
        title=name,
        content=text,
        metadata={"source_type": SourceType.TEXT},
        content_hash=sha256_of(text),
        # Pasted text is still untrusted *content* — a member who can add a
        # source could paste prompt-injection text and have the agent surface
        # it verbatim (search only filters `safety_verdict=SAFE`). The classifier
        # is the security boundary for everything agent-searchable, so leave the
        # doc `unknown` (excluded) until the coordinator clears it, same as
        # URL/crawl/file docs. content_hash is the version token the verdict
        # write is matched against (see set_document_safety).
        safety_verdict=SafetyVerdict.UNKNOWN,
    )

    chunks = chunk_text(text)
    if _count_chunks(team_id) + len(chunks) > MAX_CHUNKS_PER_TEAM:
        # Roll back — transaction will undo source + document.
        raise QuotaExceededError(f"Text produces more chunks than the remaining team budget.")

    _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)

    source.status = SourceStatus.READY
    source.save(update_fields=["status", "updated_at"])
    # Refresh annotations so the returned instance has accurate counts.
    return get_for_team(source.id, team_id) or source


@with_team_scope(canonical=True)
@transaction.atomic
def update_text_source(
    *,
    source_id: UUID,
    team_id: int,
    name: str | None,
    text: str | None,
    always_include: bool | None = None,
) -> KnowledgeSource | None:
    """
    Edit path.

    - name-only edit: single UPDATE, no re-chunk.
    - text edit: rebuild chunks from the new content. User-managed sources
      delete and recreate the document. Generated text sources update the
      existing document in place so learning runs keep a valid document id.
      Same byte/chunk quota rules apply to the new text.

    Returns the refreshed source (with annotated counts) or None if the
    source doesn't belong to this team.
    """

    try:
        source = KnowledgeSource.objects.get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None

    _ensure_editable_text_source(source)
    if always_include is not None:
        source.always_include = always_include

    generated_document = None
    if source.is_generated and (text is not None or name is not None):
        generated_document = _require_single_generated_document(team_id=team_id, source_id=source_id)

    if text is not None:
        if len(text.encode("utf-8")) > MAX_TEXT_SIZE_BYTES:
            raise TextTooLargeError(f"Text exceeds {MAX_TEXT_SIZE_BYTES} bytes.")
        chunks = chunk_text(text)
        # Post-chunk budget check. Existing chunks for this source are about to
        # be deleted, so subtract them before comparing to the cap.
        existing_chunks_for_source = KnowledgeChunk.objects.filter(team_id=team_id, source_id=source_id).count()
        if _count_chunks(team_id) - existing_chunks_for_source + len(chunks) > MAX_CHUNKS_PER_TEAM:
            raise QuotaExceededError(f"Team already near the {MAX_CHUNKS_PER_TEAM} chunk cap.")

        source.status = SourceStatus.PROCESSING
        update_fields = ["status", "updated_at"]
        if name is not None:
            source.name = name
            update_fields.append("name")
        if always_include is not None:
            update_fields.append("always_include")
        source.save(update_fields=update_fields)

        KnowledgeChunk.objects.filter(team_id=team_id, source_id=source_id).delete()
        if generated_document is not None:
            # Keep the document row so KnowledgeLearningRun.knowledge_document_id still points at it.
            document = generated_document
            document.title = name if name is not None else source.name
            document.content = text
            document.content_hash = sha256_of(text)
            document.safety_verdict = SafetyVerdict.UNKNOWN
            document.safety_reason = ""
            document.classification_attempts = 0
            document.embeddings_emitted_at = None
            document.metadata = {**(document.metadata or {}), "edited_by_user": True}
            document.save(
                update_fields=[
                    "title",
                    "content",
                    "content_hash",
                    "safety_verdict",
                    "safety_reason",
                    "classification_attempts",
                    "embeddings_emitted_at",
                    "metadata",
                    "updated_at",
                ]
            )
        else:
            KnowledgeDocument.objects.filter(team_id=team_id, source_id=source_id).delete()
            document_id = uuid.uuid4()
            document = KnowledgeDocument.objects.create(
                id=document_id,
                team_id=team_id,
                source=source,
                stable_id=str(document_id),
                title=name if name is not None else source.name,
                content=text,
                metadata={"source_type": SourceType.TEXT},
                content_hash=sha256_of(text),
                # Edited text is re-classified before it can resurface — see the
                # rationale in create_text_source. Delete+recreate gives a fresh id,
                # so there's no stale-verdict race here; content_hash still scopes
                # the eventual verdict write to exactly this content.
                safety_verdict=SafetyVerdict.UNKNOWN,
            )
        _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)
        # Editing must not put a disabled or superseded source back into search.
        source.status = SourceStatus.ERROR if _is_source_kept_out_of_search(source) else SourceStatus.READY
        source.save(update_fields=["status", "updated_at"])
    elif name is not None or always_include is not None:
        update_fields = ["updated_at"]
        if name is not None:
            source.name = name
            update_fields.append("name")
        if always_include is not None:
            update_fields.append("always_include")
        source.save(update_fields=update_fields)
        if name is not None and generated_document is not None:
            generated_document.title = name
            generated_document.metadata = {**(generated_document.metadata or {}), "edited_by_user": True}
            generated_document.save(update_fields=["title", "metadata", "updated_at"])

    return get_for_team(source.id, team_id) or source


@with_team_scope(canonical=True)
def update_url_source(
    *,
    source_id: UUID,
    team_id: int,
    name: str | None = None,
    url: str | None = None,
    crawl_mode: str | None = None,
    crawl_config: dict | None = None,
    refresh_interval: str | None = None,
    always_include: bool | None = None,
) -> UrlSourceUpdate | None:
    """
    Update a URL source's metadata and optionally claim a re-crawl.

    - name-only: single UPDATE, no network.
    - url/crawl_mode/crawl_config change: update the fields, then claim a
      refresh. The caller runs the claimed refresh, so the request never crawls.
    """
    try:
        source = KnowledgeSource.objects.get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None
    _ensure_user_managed_source(source)
    if source.source_type != SourceType.URL:
        raise InvalidUrlError("Can only update URL sources with this endpoint.")
    if source.crawl_mode == CrawlMode.NOTION:
        # The URL and the mode identify the source as Notion, and only the page cap applies to its sync.
        if (url is not None and url != source.source_url) or (
            crawl_mode is not None and crawl_mode != source.crawl_mode
        ):
            raise InvalidUrlError("A Notion source cannot change its URL or mode.")
        if crawl_config is not None:
            crawl_config = {key: value for key, value in crawl_config.items() if key == "max_pages"}

    needs_recrawl = False
    update_fields: list[str] = ["updated_at"]
    old_values: dict[str, object] = {}

    if name is not None and name != source.name:
        source.name = name
        update_fields.append("name")

    # Cadence change is metadata-only — never forces a re-crawl.
    if refresh_interval is not None and refresh_interval != source.refresh_interval:
        source.refresh_interval = refresh_interval
        update_fields.append("refresh_interval")

    if always_include is not None and always_include != source.always_include:
        source.always_include = always_include
        update_fields.append("always_include")

    if url is not None and url != source.source_url:
        normalized = _validate_url(url)
        old_values["source_url"] = source.source_url
        source.source_url = normalized
        update_fields.append("source_url")
        needs_recrawl = True

    if crawl_mode is not None and crawl_mode != source.crawl_mode:
        old_values["crawl_mode"] = source.crawl_mode
        source.crawl_mode = crawl_mode
        update_fields.append("crawl_mode")
        needs_recrawl = True

    if crawl_config is not None:
        merged = {**(source.crawl_config or {}), **crawl_config}
        if merged != source.crawl_config:
            old_values["crawl_config"] = source.crawl_config
            source.crawl_config = merged
            update_fields.append("crawl_config")
            needs_recrawl = True

    if len(update_fields) > 1:
        source.save(update_fields=update_fields)

    if needs_recrawl:
        try:
            claimed_source = claim_refresh_source(source_id=source.id, team_id=team_id)
        except KnowledgeSource.DoesNotExist:
            return None
        except SourceBusyError:
            # Refresh never started — revert config so the source doesn't
            # end up with a new URL but old content and no error signal.
            for field, value in old_values.items():
                setattr(source, field, value)
            source.save(update_fields=[*list(old_values.keys()), "updated_at"])
            raise
        return UrlSourceUpdate(source=claimed_source, is_refresh_claimed=True)

    return UrlSourceUpdate(source=get_for_team(source.id, team_id) or source, is_refresh_claimed=False)


@with_team_scope(canonical=True)
@transaction.atomic
def delete_source(source_id: UUID, team_id: int) -> bool:
    try:
        source = KnowledgeSource.objects.get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return False
    _ensure_editable_text_source(source)
    source_credentials.delete_source_credentials(team_id=team_id, reference=source.credentials_integration_id)
    source.delete()
    return True


# --- File sources ------------------------------------------------------------


# A crashed request cannot release its lock, so the lock expires just after the longest PDF parse can end.
_PDF_PARSE_LOCK_SECONDS = int(file_parse.PDF_EXTRACT_TIMEOUT_SECONDS) + 10
# The other parsers have no deadline. A lock that expired during one of those parses would admit a second parse
# for the team while the first still held a web worker.
_UNBOUNDED_PARSE_LOCK_SECONDS = 15 * 60


def file_parse_lock_key(team_id: int) -> str:
    return f"business_knowledge_file_parse:{team_id}"


def _size_cap_label(num_bytes: int) -> str:
    """Print a byte cap. Integer division by 1 MiB prints 0 MB for any cap under 1 MiB."""
    mebibytes = num_bytes / (1024 * 1024)
    if mebibytes >= 0.1:
        shown = round(mebibytes) if mebibytes >= 10 else round(mebibytes, 1)
        return f"{shown:g} MB"
    return f"{num_bytes:,} bytes"


@with_team_scope(canonical=True)
def create_file_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    file_data: bytes,
    original_filename: str,
    always_include: bool = False,
) -> KnowledgeSource:
    """
    Detect type → parse → chunk. Inline, not Temporal.

    The caller (serializer) already enforced the compressed size cap. This
    function detects the content type from magic bytes, parses the file into
    plain text, chunks it, and persists source + doc + chunks atomically.
    """

    if _count_sources(team_id) >= MAX_SOURCES_PER_TEAM:
        raise QuotaExceededError(f"Team already has {MAX_SOURCES_PER_TEAM} knowledge sources.")

    lock_key = file_parse_lock_key(team_id)
    is_pdf = file_data[:5] == b"%PDF-"
    lock_seconds = _PDF_PARSE_LOCK_SECONDS if is_pdf else _UNBOUNDED_PARSE_LOCK_SECONDS
    lock = get_client().lock(lock_key, timeout=lock_seconds, blocking=False)
    if not lock.acquire():
        raise SourceBusyError("Another file is already being processed for this project.")
    try:
        parsed = file_parse.parse_file(file_data, original_filename)
    finally:
        # After the lock expires, the key can belong to a newer request, and release refuses a lock it does not own.
        with contextlib.suppress(LockError):
            lock.release()
    text = parsed.content

    if len(text.encode("utf-8")) > MAX_PARSED_FILE_TEXT_BYTES:
        raise file_parse.FileTooLargeError(
            f"This file's text is over the {_size_cap_label(MAX_PARSED_FILE_TEXT_BYTES)} cap. "
            "Split it into smaller files."
        )

    chunks = chunk_text(text)
    content_hash = sha256_of(text)

    with transaction.atomic():
        _check_source_quota_locked(team_id)
        source = KnowledgeSource.objects.create(
            team_id=team_id,
            created_by_id=created_by_id,
            name=name,
            source_type=SourceType.FILE,
            status=SourceStatus.PROCESSING,
            original_filename=file_parse.sanitize_filename(original_filename),
            file_content_type=parsed.content_type,
            file_size_bytes=len(file_data),
            always_include=always_include,
        )

        if _count_chunks(team_id) + len(chunks) > MAX_CHUNKS_PER_TEAM:
            raise QuotaExceededError("File produces more chunks than the remaining team budget.")

        document_id = uuid.uuid4()
        document = KnowledgeDocument.objects.create(
            id=document_id,
            team_id=team_id,
            source=source,
            stable_id=str(document_id),
            title=parsed.title,
            content=text,
            metadata=parsed.metadata,
            content_hash=content_hash,
            # Files are opaque: a member can upload a PDF/DOCX they merely
            # downloaded, with hidden/embedded prompt-injection text they never
            # saw. That's "trusted user, untrusted content" — so leave the doc
            # `unknown` (excluded from agent search) until the coordinator's
            # classifier clears it, exactly like URL/crawl docs. Only pasted
            # text (which the member typed and can see) is trusted SAFE inline.
            safety_verdict=SafetyVerdict.UNKNOWN,
        )

        _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)

        source.status = SourceStatus.READY
        source.save(update_fields=["status", "updated_at"])

    return get_for_team(source.id, team_id) or source


# --- URL sources -------------------------------------------------------------


def _validate_url(url: str) -> str:
    """Normalize + SSRF check. Raises InvalidUrlError on failure."""

    try:
        normalized = url_fetch.normalize_url(url)
    except url_fetch.UrlFetchError:
        raise InvalidUrlError("Invalid URL.")
    allowed, _reason = is_url_allowed(normalized)
    if not allowed:
        raise InvalidUrlError("URL is not reachable from this environment.")
    return normalized


_PROCESSING_STALENESS_MINUTES = 10
_FAILED_PROCESSING_MESSAGE = "Processing stopped before it finished. You can retry via refresh."


def _resolve_crawl_config(raw: dict | None) -> discover.CrawlConfig:
    """
    Turn a stored/user-supplied dict into a validated ``CrawlConfig``. Applies
    hard caps defensively — we don't trust stored values not to drift past
    caps when the caps get lowered.

    All conversions are wrapped in try/except so corrupt JSON (e.g. from
    a manual admin edit) falls back to safe defaults instead of 500-ing.
    """

    if not isinstance(raw, dict):
        raw = {}
    else:
        raw = raw or {}
    try:
        max_pages = int(raw.get("max_pages", DEFAULT_MAX_PAGES))
    except (TypeError, ValueError):
        max_pages = DEFAULT_MAX_PAGES
    max_pages = max(1, min(max_pages, MAX_URLS_PER_SOURCE))

    try:
        max_depth = int(raw.get("max_depth", DEFAULT_CRAWL_MAX_DEPTH))
    except (TypeError, ValueError):
        max_depth = DEFAULT_CRAWL_MAX_DEPTH
    max_depth = max(0, min(max_depth, CRAWL_HARD_MAX_DEPTH))

    include_raw = raw.get("include_globs") or []
    exclude_raw = raw.get("exclude_globs") or []
    include_globs = tuple(str(g) for g in include_raw if isinstance(g, str))
    exclude_globs = tuple(str(g) for g in exclude_raw if isinstance(g, str))

    return discover.CrawlConfig(
        include_globs=include_globs,
        exclude_globs=exclude_globs,
        max_depth=max_depth,
        max_pages=max_pages,
    )


def _fetch_and_parse(url: str, *, etag: str | None) -> tuple[url_fetch.FetchResult, str, str]:
    """
    Fetch + parse for create/refresh paths. Returns (fetch_result, title, text).
    Raises UrlFetchFailedError / EmptyContentError on bad input.

    On 304 returns empty (title, text) — caller must check fetch.status first.
    """

    try:
        result = url_fetch.fetch_url(url, etag=etag)
    except url_fetch.UrlFetchError as exc:
        raise UrlFetchFailedError(str(exc))

    if result.status == 304:
        return result, "", ""

    if not result.body:
        raise EmptyContentError("Remote response was empty.")

    if not url_fetch.is_html_content_type(result.content_type):
        raise UrlFetchFailedError("Unsupported content type.")

    title, text = html_parse.parse_html(result.body, result.final_url, content_type=result.content_type)
    if not text.strip():
        raise EmptyContentError("Could not extract any text from the URL.")
    if len(text.encode("utf-8")) > MAX_TEXT_SIZE_BYTES:
        # Trim rather than refuse — a 2MB Wikipedia page is still useful.
        # Cut on a character boundary within the byte budget.
        raise UrlFetchFailedError("URL content exceeds the maximum allowed size.")
    return result, title, text


def _replace_source_content(
    *,
    source: KnowledgeSource,
    team_id: int,
    title: str,
    text: str,
    url: str,
    etag: str,
    content_hash: str,
) -> None:
    """
    Delete existing documents+chunks for `source` and create a fresh 1-doc/
    N-chunk set from the given text. Must be called inside a transaction.

    The chunk count budget is enforced here (after we already know the exact
    count). Existing chunks for this source are subtracted before comparison.
    """

    chunks = chunk_text(text)
    existing_chunks_for_source = KnowledgeChunk.objects.filter(team_id=team_id, source_id=source.id).count()
    if _count_chunks(team_id) - existing_chunks_for_source + len(chunks) > MAX_CHUNKS_PER_TEAM:
        raise QuotaExceededError(f"Team already near the {MAX_CHUNKS_PER_TEAM} chunk cap.")

    KnowledgeChunk.objects.filter(team_id=team_id, source_id=source.id).delete()
    KnowledgeDocument.objects.filter(team_id=team_id, source_id=source.id).delete()

    document_id = uuid.uuid4()
    # stable_id = normalized URL so crawls can upsert by (source, url)
    # and a re-fetch of the same URL keeps the same identity — helps agents
    # that cache by document id across refreshes.
    document = KnowledgeDocument.objects.create(
        id=document_id,
        team_id=team_id,
        source=source,
        stable_id=url,
        title=title or source.name,
        content=text,
        metadata={"source_type": SourceType.URL, "url": url},
        url=url,
        etag=etag,
        content_hash=content_hash,
    )
    _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)


@with_team_scope(canonical=True)
def claim_url_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    url: str,
    crawl_mode: str | None = None,
    crawl_config: dict | None = None,
    refresh_interval: str | None = None,
    always_include: bool = False,
) -> KnowledgeSource:
    """
    Create the PROCESSING claim row for a URL/crawl source *without* fetching.

    Returns immediately so the request can respond and a background worker
    (`ingest_source`) fills the content. URL normalization + SSRF validation
    still happen here so a bad URL is a synchronous 400, and the advisory lock
    + PROCESSING-state check still serialize concurrent creates per team.
    """

    normalized = _validate_url(url)

    with transaction.atomic():
        _check_source_quota_locked(team_id, reject_if_processing=True)
        source = KnowledgeSource.objects.create(
            team_id=team_id,
            created_by_id=created_by_id,
            name=name,
            source_type=SourceType.URL,
            status=SourceStatus.PROCESSING,
            source_url=normalized,
            crawl_mode=crawl_mode or CrawlMode.SINGLE,
            crawl_config=crawl_config or {},
            refresh_interval=refresh_interval or RefreshInterval.MANUAL,
            always_include=always_include,
            processing_claim_id=uuid.uuid4(),
        )
    return source


def _lock_claimed_source(source: KnowledgeSource, team_id: int) -> KnowledgeSource:
    """
    Lock the source row and confirm `source`'s run still holds the PROCESSING claim.

    Call inside `transaction.atomic()` before each write, so a timed-out run whose thread keeps going
    cannot write after `release_failed_source` or the stale sweep ended its claim.
    """
    fresh = KnowledgeSource.objects.select_for_update().get(id=source.id, team_id=team_id)
    if fresh.status != SourceStatus.PROCESSING or fresh.processing_claim_id != source.processing_claim_id:
        raise SourceClaimLostError(f"Source {source.id} is no longer claimed by this run.")
    return fresh


def _ingest_url_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    """
    Fetch + parse + chunk a single-URL source that's already claimed PROCESSING.

    Extracted from the old inline create so the same path runs both inline and
    in a background Temporal activity. Re-validates the URL (DNS may have been
    rebound between claim and fetch) and records failures on the row.
    """

    try:
        normalized = _validate_url(source.source_url)
        result, title, text = _fetch_and_parse(normalized, etag=None)
    except (InvalidUrlError, UrlFetchFailedError, EmptyContentError) as exc:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            now = timezone.now()
            fresh.status = SourceStatus.ERROR
            fresh.error_message = str(exc)
            fresh.last_refresh_at = now
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = str(exc)
            fresh.save(
                update_fields=[
                    "status",
                    "error_message",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "updated_at",
                ]
            )
        return get_for_team(source.id, team_id) or source

    content_hash = sha256_of(text)
    try:
        with transaction.atomic():
            _lock_claimed_source(source, team_id)
            _replace_source_content(
                source=source,
                team_id=team_id,
                title=title,
                text=text,
                url=result.final_url,
                etag=result.etag or "",
                content_hash=content_hash,
            )
            source.status = SourceStatus.READY
            source.last_refresh_at = timezone.now()
            source.last_refresh_status = RefreshStatus.SUCCESS
            source.last_refresh_error = ""
            source.last_etag = result.etag or ""
            source.save(
                update_fields=[
                    "status",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "last_etag",
                    "updated_at",
                ]
            )
    except QuotaExceededError:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            fresh.status = SourceStatus.ERROR
            fresh.error_message = "Quota exceeded"
            fresh.last_refresh_at = timezone.now()
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = "Quota exceeded"
            fresh.save(
                update_fields=[
                    "status",
                    "error_message",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "updated_at",
                ]
            )
        raise

    return get_for_team(source.id, team_id) or source


@with_team_scope(canonical=True)
def create_url_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    url: str,
) -> KnowledgeSource:
    """
    Synchronous single-URL ingestion: claim → fetch → parse → chunk.

    Kept for callers/tests that want the result inline; the API create path
    instead claims and hands ingestion to a background worker.
    """
    source = claim_url_source(team_id=team_id, created_by_id=created_by_id, name=name, url=url)
    return _ingest_url_source(source=source, team_id=team_id) or source


def _is_claimed_by_another_run(source: KnowledgeSource, claim_id: UUID | None) -> bool:
    return claim_id is not None and source.processing_claim_id != claim_id


@with_team_scope(canonical=True)
def ingest_source(*, source_id: UUID, team_id: int, claim_id: UUID | None = None) -> KnowledgeSource | None:
    """
    Background ingestion entry point for a freshly-claimed PROCESSING source.

    Dispatches on `crawl_mode` and reuses the same `_ingest_*` bodies as the
    synchronous create path, so create semantics (empty crawl = error, etc.)
    are identical. Called from the Temporal ingest activity and as an inline
    fallback when the workflow can't be started.
    """
    try:
        source = KnowledgeSource.objects.get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None
    if _is_claimed_by_another_run(source, claim_id):
        return source
    if source.source_type != SourceType.URL or not source.source_url:
        return source
    try:
        if source.crawl_mode == CrawlMode.NOTION:
            return _sync_notion_source(source=source, team_id=team_id)
        if source.crawl_mode and source.crawl_mode != CrawlMode.SINGLE:
            return _ingest_crawl_source(source=source, team_id=team_id)
        return _ingest_url_source(source=source, team_id=team_id)
    except SourceClaimLostError:
        logger.info("business_knowledge.ingest.claim_lost", source_id=str(source.id))
        return get_for_team(source.id, team_id)


@with_team_scope(canonical=True)
def claim_refresh_source(*, source_id: UUID, team_id: int, claim_id: UUID | None = None) -> KnowledgeSource:
    """
    Mark a URL source PROCESSING so a background worker can refresh it.

    Acquires the per-team advisory lock and enforces the single-PROCESSING
    invariant. Raises `SourceBusyError` / `InvalidUrlError` synchronously so
    the API can return 409 / 400 before kicking off the workflow.
    A retry that passes the `claim_id` already on the row gets the row back instead of `SourceBusyError`.
    """
    try:
        existing_source = KnowledgeSource.objects.only("is_generated").get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        raise
    _ensure_user_managed_source(existing_source)

    with transaction.atomic():
        _acquire_source_quota_lock(team_id)
        source = KnowledgeSource.objects.select_for_update().get(id=source_id, team_id=team_id)
        if claim_id is not None and source.status == SourceStatus.PROCESSING and source.processing_claim_id == claim_id:
            return source
        _check_source_quota_locked(team_id, reject_if_processing=True)
        source.refresh_from_db()
        _ensure_user_managed_source(source)
        if source.source_type != SourceType.URL or not source.source_url:
            raise InvalidUrlError("Only URL sources can be refreshed.")
        if source.status == SourceStatus.PROCESSING:
            raise SourceBusyError("This source is already refreshing.")
        source.status = SourceStatus.PROCESSING
        source.processing_claim_id = claim_id or uuid.uuid4()
        source.save(update_fields=["status", "processing_claim_id", "updated_at"])
    return source


def _refresh_claimed_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    try:
        if source.crawl_mode == CrawlMode.NOTION:
            return _sync_notion_source(source=source, team_id=team_id)
        if source.crawl_mode and source.crawl_mode != CrawlMode.SINGLE:
            return _refresh_crawl_source(source=source, team_id=team_id)
        return _refresh_single_source(source=source, team_id=team_id)
    except QuotaExceededError:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            fresh.status = SourceStatus.READY if fresh.documents.exists() else SourceStatus.ERROR
            fresh.last_refresh_at = timezone.now()
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = "Quota exceeded"
            if fresh.status == SourceStatus.ERROR:
                fresh.error_message = "Quota exceeded"
            fresh.save(
                update_fields=[
                    "status",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "error_message",
                    "updated_at",
                ]
            )
        raise


@with_team_scope(canonical=True)
def execute_refresh_source(*, source_id: UUID, team_id: int, claim_id: UUID | None = None) -> KnowledgeSource | None:
    """
    Actually re-fetch + rebuild a source that's already claimed PROCESSING.

    Called from a Temporal activity or as an inline fallback. The claim must
    have happened beforehand via `claim_refresh_source`.
    """
    try:
        source = KnowledgeSource.objects.get(id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None
    if _is_claimed_by_another_run(source, claim_id):
        return source

    _ensure_user_managed_source(source)
    try:
        return _refresh_claimed_source(source=source, team_id=team_id)
    except SourceClaimLostError:
        logger.info("business_knowledge.refresh.claim_lost", source_id=str(source.id))
        return get_for_team(source.id, team_id)


@with_team_scope(canonical=True)
def release_failed_source(*, source_id: UUID, team_id: int, claim_id: UUID | None, discard_documents: bool) -> None:
    """
    Move a source out of PROCESSING once its ingest or refresh activity is out of retries.

    A worker shutdown or heartbeat timeout skips the activity's own error handling, so the workflow calls this.
    `discard_documents` drops the partial index an unfinished ingest committed, so it never turns searchable.
    Only the run holding `claim_id` may release: after the stale sweep, a newer run can own the same row.
    """
    with transaction.atomic():
        source = KnowledgeSource.objects.select_for_update().filter(id=source_id, team_id=team_id).first()
        if source is None or source.status != SourceStatus.PROCESSING:
            return
        if source.processing_claim_id != claim_id:
            return
        if discard_documents:
            _delete_crawl_documents(source=source, team_id=team_id)
        has_live_documents = source.documents.filter(tombstoned_at__isnull=True).exists()
        # A Notion source that left search when Notion refused its token returns only after a sync that Notion serves.
        is_refused_notion_source = source.crawl_mode == CrawlMode.NOTION and bool(source.error_message)
        is_searchable = has_live_documents and not is_refused_notion_source
        source.status = SourceStatus.READY if is_searchable else SourceStatus.ERROR
        source.last_refresh_at = timezone.now()
        source.last_refresh_status = RefreshStatus.ERROR
        source.last_refresh_error = _FAILED_PROCESSING_MESSAGE
        if source.status == SourceStatus.ERROR and not is_refused_notion_source:
            source.error_message = _FAILED_PROCESSING_MESSAGE
        source.save(
            update_fields=[
                "status",
                "last_refresh_at",
                "last_refresh_status",
                "last_refresh_error",
                "error_message",
                "updated_at",
            ]
        )


@with_team_scope(canonical=True)
def refresh_source(*, source_id: UUID, team_id: int) -> KnowledgeSource | None:
    """
    Synchronous claim + refresh. Used by the background coordinator activity
    and kept for callers/tests that want the result inline.
    """
    try:
        claim_refresh_source(source_id=source_id, team_id=team_id)
    except KnowledgeSource.DoesNotExist:
        return None
    return execute_refresh_source(source_id=source_id, team_id=team_id)


def _refresh_single_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    try:
        # Re-validate the URL before every fetch — we don't assume stored URLs
        # are still safe (DNS may have been rebound since create time).
        normalized = _validate_url(source.source_url)
        result, title, text = _fetch_and_parse(normalized, etag=source.last_etag or None)
    except (InvalidUrlError, UrlFetchFailedError, EmptyContentError) as exc:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            # Leave existing chunks intact so queries keep working even while
            # refresh is broken — that's why last_refresh_status is separate.
            fresh.status = SourceStatus.READY if fresh.documents.exists() else SourceStatus.ERROR
            fresh.last_refresh_at = timezone.now()
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = str(exc)
            if fresh.status == SourceStatus.ERROR:
                fresh.error_message = str(exc)
            fresh.save(
                update_fields=[
                    "status",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "error_message",
                    "updated_at",
                ]
            )
        raise

    if result.status == 304:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            fresh.status = SourceStatus.READY
            fresh.last_refresh_at = timezone.now()
            fresh.last_refresh_status = RefreshStatus.NOT_MODIFIED
            fresh.last_refresh_error = ""
            # ETag occasionally rotates without content changes; store whatever
            # the server sent (or keep the previous one if absent).
            if result.etag:
                fresh.last_etag = result.etag
            fresh.save(
                update_fields=[
                    "status",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "last_etag",
                    "updated_at",
                ]
            )
        return get_for_team(source.id, team_id) or fresh

    new_hash = sha256_of(text)
    with transaction.atomic():
        fresh = _lock_claimed_source(source, team_id)
        existing_doc = (
            KnowledgeDocument.objects.filter(team_id=team_id, source_id=fresh.id).order_by("created_at").first()
        )
        content_changed = existing_doc is None or existing_doc.content_hash != new_hash
        if content_changed:
            _replace_source_content(
                source=fresh,
                team_id=team_id,
                title=title,
                text=text,
                url=result.final_url,
                etag=result.etag or "",
                content_hash=new_hash,
            )
        fresh.status = SourceStatus.READY
        fresh.last_refresh_at = timezone.now()
        # Distinct status from "no content change" — NOT_MODIFIED means
        # "server told us 304". If content hash matches despite a 200, we still
        # classify as SUCCESS (a refresh happened; it just produced no diff).
        fresh.last_refresh_status = RefreshStatus.SUCCESS
        fresh.last_refresh_error = ""
        fresh.last_etag = result.etag or ""
        fresh.error_message = ""
        fresh.save(
            update_fields=[
                "status",
                "last_refresh_at",
                "last_refresh_status",
                "last_refresh_error",
                "last_etag",
                "error_message",
                "updated_at",
            ]
        )

    return get_for_team(source.id, team_id) or fresh


# --- Crawl sources -----------------------------------------------------------


def _insert_document_and_chunks(
    *,
    source: KnowledgeSource,
    team_id: int,
    title: str,
    text: str,
    url: str,
    etag: str,
    content_hash: str,
    existing_doc: KnowledgeDocument | None,
    stable_id: str | None = None,
) -> int:
    """
    Upsert a single document (and its chunks) under a crawl source.

    `stable_id` defaults to `url`. Pass it when the URL of a document can change.

    `existing_doc` is the doc for this URL on the source, if any. When
    present, we preserve its `id` so agent citations stay stable across
    refreshes — the chunks get wiped and regenerated.

    Returns the number of chunks written.
    """

    chunks = chunk_text(text)

    if existing_doc is None:
        document = KnowledgeDocument.objects.create(
            team_id=team_id,
            source=source,
            stable_id=stable_id or url,
            title=title or source.name,
            content=text,
            metadata={"source_type": SourceType.URL, "url": url},
            url=url,
            etag=etag,
            content_hash=content_hash,
        )
    else:
        document = existing_doc
        document.title = title or document.title or source.name
        document.content = text
        document.metadata = {**(document.metadata or {}), "source_type": SourceType.URL, "url": url}
        document.url = url
        document.etag = etag
        document.content_hash = content_hash
        document.tombstoned_at = None
        # Content changed (caller only reaches this branch on a hash diff), so
        # the prior safety verdict no longer applies — re-queue for
        # classification with a fresh attempt budget. The old chunk vectors are
        # stale too (and the chunk ids may shift), so clear the embedding stamp
        # to re-embed once the new content is re-classified SAFE.
        document.safety_verdict = SafetyVerdict.UNKNOWN
        document.safety_reason = ""
        document.classification_attempts = 0
        document.embeddings_emitted_at = None
        document.save(
            update_fields=[
                "title",
                "content",
                "metadata",
                "url",
                "etag",
                "content_hash",
                "tombstoned_at",
                "safety_verdict",
                "safety_reason",
                "classification_attempts",
                "embeddings_emitted_at",
                "updated_at",
            ]
        )
        # Wipe stale chunks before re-inserting — simpler than diffing
        # chunk-by-chunk and the chunker is deterministic for stable text.
        KnowledgeChunk.objects.filter(team_id=team_id, document_id=document.id).delete()

    _bulk_create_chunks(source=source, document=document, team_id=team_id, chunks=chunks)
    return len(chunks)


@with_team_scope(canonical=True)
def create_crawl_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    url: str,
    crawl_mode: str,
    crawl_config: dict | None,
) -> KnowledgeSource:
    """
    Multi-URL ingestion.

    Happy path:
      1. Validate + normalize the entry URL (same SSRF plumbing).
      2. Claim a PROCESSING row under advisory lock so concurrent creates
         for the same team are serialized.
      3. Discover candidate URLs via sitemap / same-origin BFS.
      4. Fetch all candidates in parallel with a per-host semaphore.
      5. Insert documents + chunks in batches of `CRAWL_WRITE_BATCH_SIZE` pages,
         one transaction per batch, then mark READY.

    Failures at any stage update the claim row to ERROR so the user can
    see the failure, adjust globs, or retry.
    """

    if crawl_mode == CrawlMode.SINGLE:
        return create_url_source(team_id=team_id, created_by_id=created_by_id, name=name, url=url)

    source = claim_url_source(
        team_id=team_id,
        created_by_id=created_by_id,
        name=name,
        url=url,
        crawl_mode=crawl_mode,
        crawl_config=crawl_config,
    )
    return _ingest_crawl_source(source=source, team_id=team_id) or source


def _ingest_crawl_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    """
    Discover + fetch + chunk a multi-URL source that's already claimed
    PROCESSING. Extracted from the old inline create so the same path runs
    both inline and in a background Temporal activity.

    Unlike `_refresh_crawl_source`, an empty discovery is an *error* here —
    a brand-new source that indexed nothing should surface that, whereas a
    refresh that finds nothing keeps the existing content.
    """

    config = _resolve_crawl_config(source.crawl_config)

    def _mark_error(error_msg: str) -> KnowledgeSource:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            now = timezone.now()
            fresh.status = SourceStatus.ERROR
            fresh.error_message = error_msg
            fresh.last_refresh_at = now
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = error_msg
            fresh.save(
                update_fields=[
                    "status",
                    "error_message",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "updated_at",
                ]
            )
        return get_for_team(source.id, team_id) or source

    # A late or duplicate run must not wipe a source that another run already finished.
    if source.status != SourceStatus.PROCESSING:
        return source
    # Batches commit one at a time and chunk ids are deterministic, so a retried
    # activity first drops what the attempt before it wrote, even if it then fails early.
    _delete_crawl_documents(source=source, team_id=team_id)

    try:
        # Re-validate the entry URL (DNS may have rebound between claim and ingest).
        normalized = _validate_url(source.source_url)
    except InvalidUrlError as exc:
        return _mark_error(str(exc))

    try:
        discovery = discover.discover(source.crawl_mode, normalized, config)
    except discover.DiscoverError as exc:
        return _mark_error(str(exc))

    candidate_urls = discovery.urls
    if not candidate_urls:
        return _mark_error("Crawl discovered no URLs. Check the entry URL and globs.")

    safe_urls: list[str] = []
    for u in candidate_urls:
        try:
            safe_urls.append(_validate_url(u))
        except InvalidUrlError:
            logger.info("business_knowledge.crawl.ssrf_skipped", source_url=normalized, skipped=u)
            continue

    if not safe_urls:
        return _mark_error("Crawl discovered no safe URLs to fetch.")

    # Search reads only READY sources, so committed batches stay hidden until the last one lands.
    first_error = ""
    written_any = False
    try:
        for batch in batched(
            crawl.iter_fetch(safe_urls, prefetched=discovery.prefetched), CRAWL_WRITE_BATCH_SIZE, strict=False
        ):
            ok_outcomes = [o for o in batch if o.status == "ok"]
            if not first_error:
                first_error = next((o.error for o in batch if o.status == "error"), "")
            if not ok_outcomes:
                continue

            estimated = sum(max(1, len(o.text) // CHUNK_TARGET_CHARS) for o in ok_outcomes)
            if _count_chunks(team_id) + estimated > MAX_CHUNKS_PER_TEAM:
                _delete_crawl_documents(source=source, team_id=team_id)
                return _mark_error(f"Crawl would exceed the {MAX_CHUNKS_PER_TEAM} chunk cap.")

            with transaction.atomic():
                _lock_claimed_source(source, team_id)
                for outcome in ok_outcomes:
                    _insert_document_and_chunks(
                        source=source,
                        team_id=team_id,
                        title=outcome.title,
                        text=outcome.text,
                        url=outcome.url,
                        etag=outcome.etag,
                        content_hash=outcome.content_hash,
                        existing_doc=None,
                    )
                if _count_chunks(team_id) > MAX_CHUNKS_PER_TEAM:
                    raise QuotaExceededError(f"Crawl exceeded the {MAX_CHUNKS_PER_TEAM} chunk cap.")
            written_any = True
    except QuotaExceededError:
        _delete_crawl_documents(source=source, team_id=team_id)
        _mark_error(f"Crawl exceeded the {MAX_CHUNKS_PER_TEAM} chunk cap.")
        raise
    except SourceClaimLostError:
        raise
    except Exception:
        _delete_crawl_documents(source=source, team_id=team_id)
        raise

    if not written_any:
        return _mark_error(first_error or "All pages failed to fetch.")

    with transaction.atomic():
        fresh = _lock_claimed_source(source, team_id)
        fresh.status = SourceStatus.READY
        fresh.last_refresh_at = timezone.now()
        fresh.last_refresh_status = RefreshStatus.SUCCESS
        fresh.last_refresh_error = ""
        fresh.save(
            update_fields=[
                "status",
                "last_refresh_at",
                "last_refresh_status",
                "last_refresh_error",
                "updated_at",
            ]
        )
    return get_for_team(source.id, team_id) or source


def _delete_crawl_documents(*, source: KnowledgeSource, team_id: int) -> None:
    with transaction.atomic():
        _lock_claimed_source(source, team_id)
        KnowledgeChunk.objects.filter(team_id=team_id, source_id=source.id).delete()
        KnowledgeDocument.objects.filter(team_id=team_id, source_id=source.id).delete()


def _refresh_crawl_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    """
    Crawl refresh: re-discover + per-URL upsert-diff.

    - New URL → insert document + chunks.
    - Existing URL with changed `content_hash` → rebuild that doc's chunks
      (document row id preserved for citation stability).
    - Existing URL with unchanged hash → no DB writes.
    - Existing URL that vanished from discovery → mark tombstoned_at,
      delete chunks (keep the doc row so a later re-appearance can reuse
      the id).
    - No live page confirmed and none left → `last_refresh_status=error`.
      Live documents stay when the fetches fail. A source with none left is
      `status=error`, including when a vanished page was tombstoned and its
      replacement failed to fetch.
    """

    try:
        config = _resolve_crawl_config(source.crawl_config)
        normalized = _validate_url(source.source_url)
        try:
            discovery = discover.discover(source.crawl_mode, normalized, config)
            discovered = discovery.urls
        except discover.DiscoverError as exc:
            raise UrlFetchFailedError(str(exc)) from exc
    except (InvalidUrlError, UrlFetchFailedError) as exc:
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            fresh.status = SourceStatus.READY if fresh.documents.exists() else SourceStatus.ERROR
            fresh.last_refresh_at = timezone.now()
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = str(exc)
            if fresh.status == SourceStatus.ERROR:
                fresh.error_message = str(exc)
            fresh.save(
                update_fields=[
                    "status",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "error_message",
                    "updated_at",
                ]
            )
        raise

    # Load existing docs keyed by stable_id (== url). Pulling all of them up
    # front is cheap (we're capped at MAX_URLS_PER_SOURCE) and avoids a
    # per-URL query inside the fetch loop. `content` stays deferred: loading
    # it would hold the text of every page for the whole refresh.
    existing_by_url: dict[str, KnowledgeDocument] = {
        d.stable_id: d for d in KnowledgeDocument.objects.filter(team_id=team_id, source_id=source.id).defer("content")
    }

    # Pre-SSRF the discovered list and preserve ETags per URL for conditional GETs.
    safe_urls: list[str] = []
    for u in discovered:
        try:
            safe_urls.append(_validate_url(u))
        except InvalidUrlError:
            continue
    # Each URL is written once. A second outcome for a new URL would insert the same chunk ids again.
    safe_urls = list(dict.fromkeys(safe_urls))

    new_urls = [u for u in safe_urls if u not in existing_by_url]
    stored_urls = [u for u in safe_urls if u in existing_by_url]
    safe_urls = [u for pair in zip_longest(new_urls, stored_urls) for u in pair if u is not None]

    def _etag_for(u: str) -> str | None:
        existing = existing_by_url.get(u)
        return existing.etag if existing and existing.etag else None

    # `discovered_set` is built by normalizing the raw discovered URLs (lowercased
    # scheme+host, no fragment) so keys match `existing_by_url` (which uses the
    # normalized stable_id). We do NOT use `safe_urls` here — that would tombstone
    # URLs that transiently fail SSRF re-validation even though the sitemap still
    # lists them.
    discovered_set: set[str] = set()
    for u in discovered:
        try:
            discovered_set.add(url_fetch.normalize_url(u))
        except url_fetch.UrlFetchError:
            pass
    # An empty discovery is a failed read, not proof every stored page is gone.
    vanished_ids = [d.id for url, d in existing_by_url.items() if url not in discovered_set] if discovered else []

    any_changes = False
    first_error = ""
    retained_page = False
    # Tombstone docs whose URL vanished from discovery before any batch, so the
    # chunk cap check below does not count their chunks. Chunks go away now; the
    # sweep hard-deletes the doc row after a grace period (preserves the id in
    # case the page comes back soon).
    if vanished_ids:
        with transaction.atomic():
            _lock_claimed_source(source, team_id)
            now = timezone.now()
            KnowledgeChunk.objects.filter(team_id=team_id, document_id__in=vanished_ids).delete()
            KnowledgeDocument.objects.filter(team_id=team_id, id__in=vanished_ids, tombstoned_at__isnull=True).update(
                tombstoned_at=now, updated_at=now
            )
        any_changes = True

    # A refresh that fails part way keeps the batches it already committed. The cap is checked before every commit.
    outcomes = crawl.iter_fetch(safe_urls, etag_for=_etag_for, prefetched=discovery.prefetched)
    for batch in batched(outcomes, CRAWL_WRITE_BATCH_SIZE, strict=False):
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            for outcome in batch:
                existing = existing_by_url.pop(outcome.url, None)
                if outcome.status == "not_modified":
                    if existing is not None:
                        retained_page = True
                    # Still touch the etag so a rotation stays fresh.
                    if existing and outcome.etag and existing.etag != outcome.etag:
                        existing.etag = outcome.etag
                        existing.save(update_fields=["etag", "updated_at"])
                    continue
                if outcome.status == "error":
                    # Keep the old doc intact — partial failures shouldn't
                    # knock out a previously-working page.
                    if not first_error:
                        first_error = outcome.error
                    logger.info(
                        "business_knowledge.crawl.refresh_page_error",
                        source_id=str(source.id),
                        url=outcome.url,
                        error=outcome.error,
                    )
                    continue
                assert outcome.status == "ok"
                if existing is not None and existing.content_hash == outcome.content_hash:
                    retained_page = True
                    # No re-chunk needed. Still bump etag if we got a new one.
                    if outcome.etag and existing.etag != outcome.etag:
                        existing.etag = outcome.etag
                        existing.save(update_fields=["etag", "updated_at"])
                    continue
                _insert_document_and_chunks(
                    source=fresh,
                    team_id=team_id,
                    title=outcome.title,
                    text=outcome.text,
                    url=outcome.url,
                    etag=outcome.etag,
                    content_hash=outcome.content_hash,
                    existing_doc=existing,
                )
                any_changes = True

            if _count_chunks(team_id) > MAX_CHUNKS_PER_TEAM:
                raise QuotaExceededError(f"Refresh exceeded the {MAX_CHUNKS_PER_TEAM} chunk cap.")

    has_live_document = KnowledgeDocument.objects.filter(
        team_id=team_id, source_id=source.id, tombstoned_at__isnull=True
    ).exists()
    # A tombstone sets any_changes, so it must not count as a stored page.
    if not retained_page and (not any_changes or not has_live_document):
        if not discovered:
            error_msg = "Crawl discovered no URLs. Check the entry URL and globs."
        elif not safe_urls:
            error_msg = "Crawl discovered no safe URLs to fetch."
        else:
            error_msg = first_error or "All pages failed to fetch."
        with transaction.atomic():
            fresh = _lock_claimed_source(source, team_id)
            now = timezone.now()
            fresh.last_refresh_at = now
            fresh.last_refresh_status = RefreshStatus.ERROR
            fresh.last_refresh_error = error_msg
            if has_live_document:
                fresh.status = SourceStatus.READY
                fresh.error_message = ""
            else:
                fresh.status = SourceStatus.ERROR
                fresh.error_message = error_msg
            fresh.save(
                update_fields=[
                    "status",
                    "error_message",
                    "last_refresh_at",
                    "last_refresh_status",
                    "last_refresh_error",
                    "updated_at",
                ]
            )
        return get_for_team(source.id, team_id) or fresh

    with transaction.atomic():
        fresh = _lock_claimed_source(source, team_id)
        fresh.status = SourceStatus.READY
        fresh.last_refresh_at = timezone.now()
        fresh.last_refresh_status = RefreshStatus.SUCCESS if any_changes else RefreshStatus.NOT_MODIFIED
        fresh.last_refresh_error = ""
        fresh.error_message = ""
        fresh.save(
            update_fields=[
                "status",
                "last_refresh_at",
                "last_refresh_status",
                "last_refresh_error",
                "error_message",
                "updated_at",
            ]
        )

    return get_for_team(source.id, team_id) or fresh


# --- Notion sources ----------------------------------------------------------

NOTION_TOKEN_MISSING_MESSAGE = "This source has no Notion token. Delete it, then add it again."
NOTION_NO_PAGES_MESSAGE = (
    "PostHog found no Notion pages with content. In Notion, add the integration to the pages you want, "
    "then refresh this source."
)
# A page fetched this soon after its edit time is fetched again on the next sync, in case
# Notion reports a later edit with the same timestamp.
_NOTION_EDIT_SETTLE_TIME = datetime.timedelta(minutes=2)


@with_team_scope(canonical=True)
def claim_notion_source(
    *,
    team_id: int,
    created_by_id: int | None,
    name: str,
    token: str,
    max_pages: int | None = None,
    refresh_interval: str | None = None,
    always_include: bool = False,
) -> KnowledgeSource:
    """
    Create the PROCESSING claim row for a Notion source and store its token.

    The token check runs here so that a bad token is a synchronous 400.
    A background worker (`ingest_source`) then reads the pages.
    """
    # A project that cannot take a source now is refused before the request calls Notion.
    with transaction.atomic():
        _check_source_quota_locked(team_id, reject_if_processing=True)
    try:
        workspace_name = notion.NotionClient(token).check_token()
    except notion.NotionError as exc:
        raise InvalidNotionTokenError(str(exc)) from exc

    with transaction.atomic():
        _check_source_quota_locked(team_id, reject_if_processing=True)
        source_id = uuid7()
        source = KnowledgeSource.objects.create(
            id=source_id,
            team_id=team_id,
            created_by_id=created_by_id,
            name=name,
            source_type=SourceType.URL,
            status=SourceStatus.PROCESSING,
            source_url=NOTION_SOURCE_URL,
            crawl_mode=CrawlMode.NOTION,
            crawl_config={"max_pages": min(max_pages or DEFAULT_MAX_PAGES, NOTION_MAX_PAGES)},
            credentials_integration_id=source_credentials.store_notion_token(
                team_id=team_id,
                source_id=source_id,
                token=token,
                display_name=workspace_name or name,
                created_by_id=created_by_id,
            ),
            refresh_interval=refresh_interval or RefreshInterval.MANUAL,
            always_include=always_include,
            processing_claim_id=uuid.uuid4(),
        )
    return source


def _notion_etag(page: notion.NotionPage, fetched_at: datetime.datetime) -> str:
    try:
        edited_at = datetime.datetime.fromisoformat(page.last_edited_time)
    except ValueError:
        return ""
    if edited_at.tzinfo is None or fetched_at - edited_at < _NOTION_EDIT_SETTLE_TIME:
        return ""
    return page.last_edited_time


def _is_notion_page_current(document: KnowledgeDocument | None, page: notion.NotionPage) -> bool:
    return (
        document is not None
        and document.tombstoned_at is None
        and bool(document.etag)
        and document.etag == page.last_edited_time
    )


def _finish_notion_sync(
    *,
    source: KnowledgeSource,
    team_id: int,
    refresh_status: str,
    error: str,
    is_access_refused: bool = False,
    is_listing_read: bool = False,
) -> KnowledgeSource | None:
    """
    Release the claim.

    The source stays READY while it has a live document, so a sync that Notion could not serve keeps the old pages.
    When Notion refuses the token, the customer withdrew the access, so the source leaves READY and search skips it.
    It returns to READY only after Notion serves a listing again, not after a sync that failed for another reason.
    """
    with transaction.atomic():
        fresh = _lock_claimed_source(source, team_id)
        has_live_document = KnowledgeDocument.objects.filter(
            team_id=team_id, source_id=source.id, tombstoned_at__isnull=True
        ).exists()
        # `error_message` is empty on a READY source, so a value here means the source was out of search before this run.
        was_out_of_search = bool(fresh.error_message)
        if has_live_document and not is_access_refused and (is_listing_read or not was_out_of_search):
            fresh.status = SourceStatus.READY
            fresh.error_message = ""
        else:
            error = error or NOTION_NO_PAGES_MESSAGE
            refresh_status = RefreshStatus.ERROR
            fresh.status = SourceStatus.ERROR
            # A failure that is not a refusal keeps the reason the source left search.
            if is_access_refused or not was_out_of_search or is_listing_read:
                fresh.error_message = error
        fresh.last_refresh_at = timezone.now()
        fresh.last_refresh_status = refresh_status
        fresh.last_refresh_error = error
        fresh.save(
            update_fields=[
                "status",
                "error_message",
                "last_refresh_at",
                "last_refresh_status",
                "last_refresh_error",
                "updated_at",
            ]
        )
    return get_for_team(source.id, team_id) or fresh


@frozen
class _FetchedNotionPage:
    page: notion.NotionPage
    text: str
    etag: str


@frozen
class _NotionFetchResult:
    fetched: list[_FetchedNotionPage]
    # Pages that Notion served with no text. Their stored documents hold content that no longer exists.
    cleared_page_ids: list[str]
    # Empty unless the sync must stop after these pages.
    error: str = ""
    is_access_refused: bool = False


def _touch_notion_claim(source: KnowledgeSource, team_id: int) -> None:
    # The stale-claim sweep ends a claim whose row is not written for several minutes,
    # and the requests for one batch of pages can take longer than that.
    KnowledgeSource.objects.filter(
        id=source.id,
        team_id=team_id,
        status=SourceStatus.PROCESSING,
        processing_claim_id=source.processing_claim_id,
    ).update(updated_at=timezone.now())


def _tombstone_notion_documents(*, source: KnowledgeSource, team_id: int, document_ids: list[UUID]) -> None:
    with transaction.atomic():
        _lock_claimed_source(source, team_id)
        now = timezone.now()
        KnowledgeChunk.objects.filter(team_id=team_id, document_id__in=document_ids).delete()
        KnowledgeDocument.objects.filter(team_id=team_id, id__in=document_ids).update(tombstoned_at=now, updated_at=now)


def _fetch_notion_pages(
    client: notion.NotionClient, pages: tuple[notion.NotionPage, ...], *, source: KnowledgeSource, team_id: int
) -> _NotionFetchResult:
    fetched: list[_FetchedNotionPage] = []
    cleared_page_ids: list[str] = []
    for page in pages:
        _touch_notion_claim(source, team_id)
        fetched_at = timezone.now()
        try:
            body = client.page_markdown(page.id)
        except notion.NotionNotFoundError:
            # The page left the integration after the listing. The next sync tombstones it.
            continue
        except notion.NotionPageTooLargeError:
            logger.info("business_knowledge.notion.page_too_large", source_id=str(source.id), page_id=page.id)
            continue
        except notion.NotionError as exc:
            # The token, the time budget or Notion itself failed, so every later page would fail the same way.
            return _NotionFetchResult(
                fetched=fetched,
                cleared_page_ids=cleared_page_ids,
                error=str(exc),
                is_access_refused=isinstance(exc, notion.NotionAuthError),
            )
        content = "\n\n".join(part for part in (page.properties_text, body) if part).strip()
        # The title goes to the agent with the chunks, so the safety classifier must read it too.
        text = "\n\n".join(part for part in (page.title, content) if part)
        if not content:
            cleared_page_ids.append(page.id)
        elif len(text.encode("utf-8")) > MAX_TEXT_SIZE_BYTES:
            logger.info("business_knowledge.notion.page_too_large", source_id=str(source.id), page_id=page.id)
        else:
            fetched.append(_FetchedNotionPage(page=page, text=text, etag=_notion_etag(page, fetched_at)))
    return _NotionFetchResult(fetched=fetched, cleared_page_ids=cleared_page_ids)


def _write_notion_pages(
    *,
    source: KnowledgeSource,
    team_id: int,
    fetched: list[_FetchedNotionPage],
    existing_by_page_id: dict[str, KnowledgeDocument],
) -> bool:
    """Upsert the fetched pages in one transaction. Return whether any document changed."""
    if not fetched:
        return False
    # Checked before the insert, so a batch that cannot fit never chunks its text inside the transaction.
    estimated_chunks = sum(max(1, len(item.text) // CHUNK_TARGET_CHARS) for item in fetched)
    if _count_chunks(team_id) + estimated_chunks > MAX_CHUNKS_PER_TEAM:
        raise QuotaExceededError(f"Notion sync would exceed the {MAX_CHUNKS_PER_TEAM} chunk cap.")
    any_changes = False
    with transaction.atomic():
        fresh = _lock_claimed_source(source, team_id)
        for item in fetched:
            content_hash = sha256_of(item.text)
            document = existing_by_page_id.get(item.page.id)
            if document is not None and document.tombstoned_at is None and document.content_hash == content_hash:
                # A rename changes the title and the URL of a page and leaves its text as it was.
                metadata = {"etag": item.etag, "title": item.page.title or document.title, "url": item.page.url}
                changed = [field for field, value in metadata.items() if getattr(document, field) != value]
                if changed:
                    for field in changed:
                        setattr(document, field, metadata[field])
                    document.save(update_fields=[*changed, "updated_at"])
                    any_changes = any_changes or changed != ["etag"]
                continue
            _insert_document_and_chunks(
                source=fresh,
                team_id=team_id,
                title=item.page.title,
                text=item.text,
                url=item.page.url,
                etag=item.etag,
                content_hash=content_hash,
                existing_doc=document,
                stable_id=item.page.id,
            )
            any_changes = True
        if _count_chunks(team_id) > MAX_CHUNKS_PER_TEAM:
            raise QuotaExceededError(f"Notion sync exceeded the {MAX_CHUNKS_PER_TEAM} chunk cap.")
    return any_changes


def _sync_notion_source(*, source: KnowledgeSource, team_id: int) -> KnowledgeSource | None:
    """
    Read every Notion page shared with the source's integration and upsert one document for each.

    The first ingest and every refresh run this same path, so a retried or interrupted run continues:
    - New page: insert the document and its chunks.
    - Page with a new edit time and new content: rebuild its chunks. The document id stays.
    - Page with the stored edit time: no request to Notion and no write.
    - Stored page that Notion no longer lists, or now serves with no text: tombstone it and delete its chunks.
    """
    # A late or duplicate run must not write to a source that another run already finished.
    if source.status != SourceStatus.PROCESSING:
        return source

    token = source_credentials.read_notion_token(team_id=team_id, reference=source.credentials_integration_id)
    if token is None:
        return _finish_notion_sync(
            source=source, team_id=team_id, refresh_status=RefreshStatus.ERROR, error=NOTION_TOKEN_MISSING_MESSAGE
        )

    client = notion.NotionClient(
        token,
        deadline=time.monotonic() + NOTION_SYNC_TIME_BUDGET.total_seconds(),
        max_page_bytes=NOTION_MAX_PAGE_RESPONSE_BYTES,
    )
    max_pages = min(_resolve_crawl_config(source.crawl_config).max_pages, NOTION_MAX_PAGES)
    pages: list[notion.NotionPage] = []
    listed_page_ids: set[str] = set()
    try:
        for page in client.iter_pages(limit=NOTION_MAX_LISTED_PAGES + 1):
            listed_page_ids.add(page.id)
            if len(pages) < max_pages:
                pages.append(page)
    except notion.NotionError as exc:
        return _finish_notion_sync(
            source=source,
            team_id=team_id,
            refresh_status=RefreshStatus.ERROR,
            error=str(exc),
            is_access_refused=isinstance(exc, notion.NotionAuthError),
        )

    # `content` stays deferred: loading it would hold the text of every page for the whole sync.
    existing_by_page_id: dict[str, KnowledgeDocument] = {
        d.stable_id: d for d in KnowledgeDocument.objects.filter(team_id=team_id, source_id=source.id).defer("content")
    }
    # A complete listing is the allowlist, also when it is empty: a page that is not on it is no longer shared.
    # The page cap limits what one sync reads. A shared page past the cap keeps its stored document.
    is_listing_complete = len(listed_page_ids) <= NOTION_MAX_LISTED_PAGES
    vanished_ids = [
        d.id
        for page_id, d in existing_by_page_id.items()
        if is_listing_complete and page_id not in listed_page_ids and d.tombstoned_at is None
    ]
    any_changes = bool(vanished_ids)
    if vanished_ids:
        _tombstone_notion_documents(source=source, team_id=team_id, document_ids=vanished_ids)

    error = ""
    is_access_refused = False
    changed_pages = [page for page in pages if not _is_notion_page_current(existing_by_page_id.get(page.id), page)]
    for batch in batched(changed_pages, CRAWL_WRITE_BATCH_SIZE, strict=False):
        result = _fetch_notion_pages(client, batch, source=source, team_id=team_id)
        error, is_access_refused = result.error, result.is_access_refused
        cleared_ids = [
            existing_by_page_id[page_id].id
            for page_id in result.cleared_page_ids
            if page_id in existing_by_page_id and existing_by_page_id[page_id].tombstoned_at is None
        ]
        if cleared_ids:
            _tombstone_notion_documents(source=source, team_id=team_id, document_ids=cleared_ids)
            any_changes = True
        try:
            if _write_notion_pages(
                source=source, team_id=team_id, fetched=result.fetched, existing_by_page_id=existing_by_page_id
            ):
                any_changes = True
        except QuotaExceededError as exc:
            error = str(exc)
        if error:
            break

    if error:
        refresh_status: str = RefreshStatus.ERROR
    else:
        refresh_status = RefreshStatus.SUCCESS if any_changes else RefreshStatus.NOT_MODIFIED
    return _finish_notion_sync(
        source=source,
        team_id=team_id,
        refresh_status=refresh_status,
        error=error,
        is_access_refused=is_access_refused,
        is_listing_read=True,
    )


# ---------------------------------------------------------------------------
# AI agent read-path
# ---------------------------------------------------------------------------


@with_team_scope(canonical=True)
def has_ready_sources(team_id: int) -> bool:
    """True when the team has at least one searchable chunk."""
    return _safe_chunks_qs(team_id).exists()


@with_team_scope(canonical=True)
def has_maintained_sources(team_id: int) -> bool:
    """`has_ready_sources`, minus the try-it-once-and-never-return shape.

    For a caller deciding whether to spend prompt space describing this team's knowledge base.
    Searches leave no trace anywhere — no hit counters, no `last_searched_at`, no analytics
    event — so this reads the rows for evidence of upkeep instead of for evidence of use. Any
    of a second source, an `always_include` pin, a configured refresh cadence, more than
    `TRIAL_MAX_CHUNKS` searchable chunks, or a source touched inside `TRIAL_QUIET_PERIOD` counts
    as maintained; only the full trial shape fails.

    Only sources with SAFE, searchable content count — both the second-source shortcut and the
    chunk bar sit behind the exact gate the search path uses (`_safe_chunks_qs`). Search returns
    nothing for UNSAFE or still-`UNKNOWN` content, so a base made only of those would render a
    prompt section promising a searchable base that comes back empty. A freshly-created source
    whose documents haven't classified SAFE yet reads as not-yet-maintained and starts counting
    on the run after its first ingest finishes — the same "resolved fresh per run" posture the
    scout runner relies on.

    The content bar counts chunks, not documents: an upload or a paste is one document however
    long, so a document count would read a book-length handbook as a one-item trial (see the
    note on `TRIAL_MAX_CHUNKS`). It caps the scan at `TRIAL_MAX_CHUNKS + 1` rows rather than
    counting the whole base, because this runs once per scout run and several scouts on a team
    can be due in the same coordinator tick. `updated_at` is load-bearing too, and only
    trustworthy because the disqualifier already requires a manual source: the refresh
    coordinator stamps `updated_at` on every pass of an auto-refreshing source (a 304 included),
    so recency on those proves a cron ran, not that a human returned.
    """
    has_safe_content = Exists(_safe_chunks_qs(team_id).filter(source_id=OuterRef("pk")))
    sources = list(
        KnowledgeSource.objects.filter(team_id=team_id, status=SourceStatus.READY)
        .filter(has_safe_content)
        .values("id", "refresh_interval", "always_include", "updated_at")[:2]
    )
    if not sources:
        return False
    if len(sources) > 1:
        return True
    (only,) = sources
    updated_at = only["updated_at"]
    if (
        only["always_include"]
        or only["refresh_interval"] != RefreshInterval.MANUAL
        or (updated_at is not None and updated_at > timezone.now() - TRIAL_QUIET_PERIOD)
    ):
        return True
    # A lone old manual source is a real base, not a tire-kick, only above TRIAL_MAX_CHUNKS
    # searchable chunks. Slice to one past the bar so the query stops at 3 rows instead of a
    # COUNT(*) over a base that can run to 100k chunks.
    searchable_over_bar = (
        _safe_chunks_qs(team_id).filter(source_id=only["id"]).values_list("id", flat=True)[: TRIAL_MAX_CHUNKS + 1]
    )
    return len(searchable_over_bar) > TRIAL_MAX_CHUNKS


@with_team_scope(canonical=True)
def get_always_on_context(team_id: int) -> "list[KnowledgeSearchResult]":
    """Return all SAFE/READY chunks from always_include sources, hard-capped by chars.

    Same safety gate as search — fails closed for UNKNOWN/unsafe/tombstoned/non-READY.
    Output is truncated to MAX_ALWAYS_ON_CONTEXT_CHARS worth of chunk content so
    always-on injection can't blow the prompt budget.
    """
    chunks = (
        _safe_chunks_qs(team_id)
        .filter(source__always_include=True)
        .select_related("source", "document")
        .only(
            "id",
            "source_id",
            "document_id",
            "heading_path",
            "ordinal",
            "content",
            "source__name",
            "source__source_type",
            "source__is_generated",
            "document__title",
            "document__url",
        )
        .order_by("source_id", "document_id", "ordinal")
    )

    results: list[KnowledgeSearchResult] = []
    total_chars = 0
    for c in chunks:
        # Account for the "\n\n" separator the caller joins chunks with, so the
        # assembled text honors the cap precisely (no mid-sentence slice downstream).
        separator = 2 if results else 0
        if total_chars + separator + len(c.content) > MAX_ALWAYS_ON_CONTEXT_CHARS:
            break
        total_chars += separator + len(c.content)
        results.append(_result_from_chunk(c))
    return results


def is_available_for_team(team: Team) -> bool:
    """Ready sources — the full "should agents use BK?" predicate.

    Accepts a child-environment team: knowledge rows are project-scoped under the canonical
    parent, and `has_ready_sources` is `canonical=True` (it does not resolve the parent itself),
    so a child id is resolved here.
    """
    return has_ready_sources(team.parent_team_id or team.id)


def is_maintained_for_team(team: Team) -> bool:
    """A maintained knowledge base — the "is this worth prompt space?" predicate.

    Stricter than `is_available_for_team`, and for a different question. A tool decides whether
    it can serve a search (availability); a prompt section decides whether every run on this
    project should carry a description of the knowledge base (upkeep, per
    `has_maintained_sources`). Reach for availability when the caller only searches on demand.

    Like `is_available_for_team`, resolves a child-environment team to its canonical parent
    before reading the (canonical-scoped) source rows — the scout runner passes the run's team,
    which may be a child env.
    """
    return has_maintained_sources(team.parent_team_id or team.id)


# ---------------------------------------------------------------------------
# Semantic search helpers (hybrid retrieval, gated on use_semantic)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _SemanticCandidate:
    """A chunk_id + cosineDistance returned from ClickHouse vector search."""

    chunk_id: UUID
    distance: float


def _semantic_chunk_candidates(
    team_id: int,
    query_embedding: list[float],
    *,
    limit: int,
    document_ids: list[str] | None = None,
    ch_limit: int | None = None,
) -> list[_SemanticCandidate]:
    """
    Vector search over document_embeddings for BK chunks.

    Returns up to ``limit * BK_SEMANTIC_OVERFETCH`` candidates under the
    distance cutoff, ordered by cosineDistance ASC. The caller re-joins to
    Postgres for safety filters and trims to ``limit``.

    ``document_ids`` filters ``metadata.document_id`` (the knowledge document),
    not the embedding row's ``document_id`` column, which stores the chunk id.
    """
    from posthog.hogql import ast  # noqa: PLC0415 — keeps HogQL compiler off the import path
    from posthog.hogql.query import execute_hogql_query  # noqa: PLC0415

    from posthog.clickhouse.query_tagging import Feature, Product, tag_queries  # noqa: PLC0415
    from posthog.models.team.team import Team  # noqa: PLC0415

    resolved_limit = ch_limit if ch_limit is not None else limit * BK_SEMANTIC_OVERFETCH
    document_filter = ""
    if document_ids is not None:
        document_filter = "AND JSONExtractString(metadata, 'document_id') IN {document_ids}"

    # Distance is computed in the inner SELECT and filtered in the outer WHERE
    # so cosineDistance runs once per row (ClickHouse can't reuse a SELECT alias
    # in the same level's WHERE — WHERE is evaluated first). Matters at 1536 dims.
    hogql_query = f"""
        SELECT document_id, distance
        FROM (
            SELECT
                document_id,
                cosineDistance(embedding, {{embedding}}) AS distance
            FROM document_embeddings
            WHERE model_name = {{model_name}}
              AND product = {{product}}
              AND document_type = {{document_type}}
              AND team_id = {{team_id}}
              {document_filter}
        )
        WHERE distance < {{cutoff}}
        ORDER BY distance ASC
        LIMIT {{limit}}
    """

    placeholders: dict[str, ast.Expr] = {
        "embedding": ast.Constant(value=query_embedding),
        "model_name": ast.Constant(value=BK_EMBEDDING_MODEL),
        "product": ast.Constant(value=BK_EMBEDDING_PRODUCT),
        "document_type": ast.Constant(value=BK_EMBEDDING_DOCUMENT_TYPE),
        "team_id": ast.Constant(value=team_id),
        "cutoff": ast.Constant(value=BK_SEMANTIC_DISTANCE_CUTOFF),
        "limit": ast.Constant(value=resolved_limit),
    }
    if document_ids is not None:
        placeholders["document_ids"] = ast.Constant(value=document_ids)

    team = Team.objects.get(pk=team_id)
    tag_queries(product=Product.CONVERSATIONS, feature=Feature.SEMANTIC_SEARCH)
    result = execute_hogql_query(
        query=hogql_query,
        team=team,
        placeholders=placeholders,
    )

    candidates: list[_SemanticCandidate] = []
    for row in result.results or []:
        doc_id_str, distance = row
        try:
            candidates.append(_SemanticCandidate(chunk_id=UUID(doc_id_str), distance=float(distance)))
        except (ValueError, TypeError):
            continue
    return candidates


def _rrf_fuse(
    fts_chunk_ids: list[UUID],
    semantic_candidates: list[_SemanticCandidate],
    *,
    k: int = BK_RRF_K,
    score_floor: float = BK_RRF_SCORE_FLOOR,
) -> list[UUID]:
    """
    Reciprocal Rank Fusion of FTS anchors and semantic candidates.

    Each list contributes 1/(k + rank) per candidate. FTS anchors are always
    kept (they're real lexical matches against SAFE/READY content); only
    semantic-ONLY candidates are subject to ``score_floor``, so a borderline
    semantic hit on an off-topic query is dropped without trimming the
    legitimate FTS tail.

    Semantic candidates are deduped by chunk_id first: the shared
    ``document_embeddings`` table is a ReplacingMergeTree that we do NOT read
    with FINAL, so a re-emitted chunk can appear as several rows. Keeping the
    first occurrence (the CH query is ordered by distance ASC, so that's the
    closest) prevents a duplicated vector from double-counting its RRF score.
    """
    scores: dict[UUID, float] = defaultdict(float)
    fts_ids = set(fts_chunk_ids)

    for rank, chunk_id in enumerate(fts_chunk_ids, start=1):
        scores[chunk_id] += 1.0 / (k + rank)

    seen_semantic: set[UUID] = set()
    semantic_rank = 0
    for candidate in semantic_candidates:
        if candidate.chunk_id in seen_semantic:
            continue
        seen_semantic.add(candidate.chunk_id)
        semantic_rank += 1
        scores[candidate.chunk_id] += 1.0 / (k + semantic_rank)

    # FTS anchors bypass the floor; semantic-only candidates must clear it.
    fused = [(cid, score) for cid, score in scores.items() if cid in fts_ids or score >= score_floor]
    fused.sort(key=lambda x: x[1], reverse=True)
    return [cid for cid, _score in fused]


def _safe_chunks_qs(team_id: int, *, library_id: UUID | None = None) -> QuerySet[KnowledgeChunk]:
    """Base queryset for searchable/readable chunks: team-scoped + all safety gates."""
    queryset = KnowledgeChunk.objects.filter(
        team_id=team_id,
        source__status=SourceStatus.READY,
        document__tombstoned_at__isnull=True,
        document__safety_verdict=SafetyVerdict.SAFE,
    )
    if library_id is not None:
        # Subquery, not a Python list: a learned library can hold every generated source.
        queryset = queryset.filter(
            source_id__in=KnowledgeLibrarySource.objects.filter(team_id=team_id, library_id=library_id).values(
                "source_id"
            )
        )
    return queryset


def _library_has_sources(team_id: int, library_id: UUID) -> bool:
    return KnowledgeLibrarySource.objects.filter(team_id=team_id, library_id=library_id).exists()


def _library_document_ids(team_id: int, library_id: UUID) -> list[str] | None:
    """Document ids for a library-scoped semantic query.

    None means the library is over the ClickHouse IN cap, so the caller skips the predicate.
    """
    ids = list(
        KnowledgeDocument.objects.filter(
            team_id=team_id,
            tombstoned_at__isnull=True,
            source_id__in=KnowledgeLibrarySource.objects.filter(team_id=team_id, library_id=library_id).values(
                "source_id"
            ),
        ).values_list("id", flat=True)[: BK_LIBRARY_SEMANTIC_DOCUMENT_CAP + 1]
    )
    if len(ids) > BK_LIBRARY_SEMANTIC_DOCUMENT_CAP:
        return None
    return [str(document_id) for document_id in ids]


@dataclass(frozen=True)
class KnowledgeSearchResult:
    """A single chunk returned by a knowledge search, with source context."""

    chunk_id: UUID
    source_id: UUID
    source_name: str
    source_type: str
    document_id: UUID
    document_title: str
    heading_path: str
    ordinal: int
    content: str
    is_generated: bool = False
    url: str = ""
    matched_by: SearchMatch = SearchMatch.CONTEXT
    # 1 - cosine distance to the query. None when the semantic index did not return this chunk.
    similarity: float | None = None


def _search_match(*, keyword: bool, semantic: bool) -> SearchMatch:
    if keyword and semantic:
        return SearchMatch.BOTH
    if keyword:
        return SearchMatch.KEYWORD
    if semantic:
        return SearchMatch.SEMANTIC
    return SearchMatch.CONTEXT


def _result_from_chunk(
    chunk: KnowledgeChunk,
    *,
    matched_by: SearchMatch = SearchMatch.CONTEXT,
    semantic_distance: float | None = None,
) -> KnowledgeSearchResult:
    return KnowledgeSearchResult(
        chunk_id=chunk.id,
        source_id=chunk.source_id,
        source_name=chunk.source.name,
        source_type=chunk.source.source_type,
        document_id=chunk.document_id,
        document_title=chunk.document.title,
        heading_path=chunk.heading_path,
        ordinal=chunk.ordinal,
        content=chunk.content,
        is_generated=bool(chunk.source.is_generated),
        url=chunk.document.url,
        matched_by=matched_by,
        similarity=None if semantic_distance is None else round(1.0 - semantic_distance, 3),
    )


def search_knowledge(
    team_id: int,
    query: str,
    *,
    limit: int = 10,
    use_semantic: bool = False,
    query_embedding: list[float] | None = None,
    library_id: UUID | None = None,
    trace: RetrievalTrace | None = None,
    usage_team_id: int | None = None,
) -> list[KnowledgeSearchResult]:
    """
    Run one knowledge search, metered as one query when ``trace`` is given.

    Every product surface passes its ``RetrievalTrace``, so every retrieval is metered, whatever it
    returns.
    Only offline evals and tests search without a trace. A search that raises meters nothing.
    The query is metered to ``usage_team_id`` (the canonical team) when given, else to ``team_id``.
    """
    results = _search_knowledge(
        team_id,
        query,
        limit=limit,
        use_semantic=use_semantic,
        query_embedding=query_embedding,
        library_id=library_id,
    )
    if trace is not None:
        billing.record_query(
            team_id=usage_team_id if usage_team_id is not None else team_id,
            trace_id=trace.trace_id,
            surface=trace.surface,
        )
    return results


@with_team_scope(canonical=True)
def _search_knowledge(
    team_id: int,
    query: str,
    *,
    limit: int = 10,
    use_semantic: bool = False,
    query_embedding: list[float] | None = None,
    library_id: UUID | None = None,
) -> list[KnowledgeSearchResult]:
    """
    Hybrid (lexical + semantic) relevance search over BK chunks.

    When ``use_semantic=False`` (default / flag off), this is pure FTS — the
    existing keyword path byte-for-byte.

    When ``use_semantic=True``, the caller must also pass ``query_embedding``
    (the pre-computed query vector). Both FTS and vector results are fused via
    Reciprocal Rank Fusion (RRF), safety-re-joined against Postgres, trimmed
    to ``limit``, and ordinal-neighbour-expanded.
    """
    limit = max(1, min(limit, BK_SEARCH_MAX_LIMIT))

    if library_id is not None and not _library_has_sources(team_id, library_id):
        return []

    semantic_document_ids: list[str] | None = None
    semantic_ch_limit: int | None = None
    if library_id is not None and use_semantic and query_embedding:
        semantic_document_ids = _library_document_ids(team_id, library_id)
        if semantic_document_ids is None:
            semantic_ch_limit = BK_LIBRARY_SEMANTIC_UNFILTERED_LIMIT
        elif not semantic_document_ids:
            use_semantic = False

    # --- FTS anchors (always computed) ---
    processed = process_query(query)
    fts_anchors: list[KnowledgeChunk] = []
    if processed is not None:
        processed = processed.replace(" & ", " | ")
        search_query = SearchQuery(processed, config="english", search_type="raw")
        fts_anchors = list(
            _safe_chunks_qs(team_id, library_id=library_id)
            .filter(content_search_vector=search_query)
            .annotate(rank=SearchRank(F("content_search_vector"), search_query))
            .only("id", "document_id", "ordinal", "char_count")
            .order_by("-rank", "char_count", "id")[:limit]
        )
    fts_anchor_ids = [a.id for a in fts_anchors]

    # --- Semantic candidates (hybrid path only) ---
    semantic_candidates: list[_SemanticCandidate] = []
    if use_semantic and query_embedding:
        semantic_candidates = _semantic_chunk_candidates(
            team_id,
            query_embedding,
            limit=limit,
            document_ids=semantic_document_ids,
            ch_limit=semantic_ch_limit,
        )
        if library_id is not None and semantic_document_ids is None and semantic_candidates:
            # Drop non-members before RRF: they take semantic ranks and push members under the score floor.
            member_ids = set(
                _safe_chunks_qs(team_id, library_id=library_id)
                .filter(id__in=[candidate.chunk_id for candidate in semantic_candidates])
                .values_list("id", flat=True)
            )
            semantic_candidates = [c for c in semantic_candidates if c.chunk_id in member_ids]
    keyword_ids = set(fts_anchor_ids)
    semantic_distances: dict[UUID, float] = {}
    for candidate in semantic_candidates:
        # Candidates arrive closest first, and a re-emitted chunk can appear twice.
        semantic_distances.setdefault(candidate.chunk_id, candidate.distance)

    # --- Fusion or FTS-only ---
    # Fusion requires an actual embedding; when it's None (e.g. embedding-service
    # timeout) semantic_candidates is empty, so fall through to the FTS-only
    # branch which reuses the already-filtered, rank-ordered anchors.
    if use_semantic and query_embedding and (fts_anchor_ids or semantic_candidates):
        fused_ids = _rrf_fuse(fts_anchor_ids, semantic_candidates)
        if not fused_ids:
            return []
        # Semantic candidates may reference now-unsafe/tombstoned chunks, so we
        # re-join against Postgres with all safety filters and trim after.
        fetch_limit = limit * BK_SEMANTIC_OVERFETCH
        anchor_chunks = list(
            _safe_chunks_qs(team_id, library_id=library_id)
            .filter(id__in=fused_ids[:fetch_limit])
            .only("id", "document_id", "ordinal")
        )
        if not anchor_chunks:
            return []
        id_to_rank = {cid: rank for rank, cid in enumerate(fused_ids)}
        anchor_chunks.sort(key=lambda c: id_to_rank.get(c.id, len(fused_ids)))
        anchor_chunks = anchor_chunks[:limit]
    elif fts_anchors:
        # FTS anchors are already safety-filtered — use them directly (no
        # extra query). Already ordered by rank from the FTS query.
        anchor_chunks = fts_anchors
    else:
        return []

    # --- Ordinal neighbour expansion ---
    doc_rank: dict[UUID, int] = {}
    wanted_ordinals: dict[UUID, set[int]] = {}
    for rank, anchor in enumerate(anchor_chunks):
        doc_rank.setdefault(anchor.document_id, rank)
        wanted_ordinals.setdefault(anchor.document_id, set()).update(
            (anchor.ordinal - 1, anchor.ordinal, anchor.ordinal + 1)
        )

    window_filter = reduce(
        or_,
        (Q(document_id=doc_id, ordinal__in=sorted(ords)) for doc_id, ords in wanted_ordinals.items()),
    )

    chunks = (
        _safe_chunks_qs(team_id, library_id=library_id)
        .filter(window_filter)
        .select_related("source", "document")
        .only(
            "id",
            "source_id",
            "document_id",
            "heading_path",
            "ordinal",
            "content",
            "source__name",
            "source__source_type",
            "source__is_generated",
            "document__title",
            "document__url",
        )
    )

    ordered = sorted(chunks, key=lambda c: (doc_rank.get(c.document_id, len(anchor_chunks)), c.ordinal))

    return [
        _result_from_chunk(
            c,
            matched_by=_search_match(keyword=c.id in keyword_ids, semantic=c.id in semantic_distances),
            semantic_distance=semantic_distances.get(c.id),
        )
        for c in ordered
    ]


def _capture_query_embedding(team_id: int, response: EmbeddingResponse, trace: RetrievalTrace) -> None:
    llm_telemetry.capture_embedding(
        team_id=team_id,
        input_tokens=response.tokens_used,
        trace_id=trace.trace_id,
        properties=llm_telemetry.retrieval_properties(
            team_id=team_id, trace=trace, feature=llm_telemetry.RETRIEVAL_EMBEDDING_FEATURE
        ),
    )


def search_knowledge_for_team(
    team: Team,
    query: str,
    *,
    trace: RetrievalTrace,
    limit: int = 10,
    library_id: UUID | None = None,
) -> list[KnowledgeSearchResult]:
    """
    Sync orchestration of hybrid BK search: embed the query, then call
    ``search_knowledge``. Falls back to FTS-only on any embedding failure.

    Used by the DRF search endpoint (sync view). The async path is
    ``async_search_knowledge_for_team``. Both share ``search_knowledge``.
    """
    # Rows are stored under the parent team, and a child environment can reach this through an environment token.
    canonical_team_id = resolve_effective_team_id(team.id)
    if library_id is not None:
        with team_scope(canonical_team_id, canonical=True):
            if not _library_has_sources(canonical_team_id, library_id):
                billing.record_query(team_id=canonical_team_id, trace_id=trace.trace_id, surface=trace.surface)
                return []
    embedding: list[float] | None = None
    try:
        response = generate_embedding(team, query, model=BK_EMBEDDING_MODEL, timeout=BK_QUERY_EMBEDDING_TIMEOUT)
        embedding = response.embedding
        _capture_query_embedding(team.id, response, trace)
    except Exception:
        logger.warning("bk_query_embedding_failed", team_id=team.id, exc_info=True)
    return search_knowledge(
        canonical_team_id,
        query,
        limit=limit,
        use_semantic=embedding is not None,
        query_embedding=embedding,
        library_id=library_id,
        trace=trace,
    )


async def async_search_knowledge_for_team(
    team: Team,
    query: str,
    *,
    trace: RetrievalTrace,
    limit: int = 10,
) -> list[KnowledgeSearchResult]:
    """Async hybrid search. Embedding failure or timeout falls back to full-text search."""
    # The search stays on `team.id` because callers only authorize `team`; usage belongs to the parent.
    usage_team_id = await database_sync_to_async(resolve_effective_team_id, thread_sensitive=False)(team.id)
    embedding: list[float] | None = None
    try:
        response = await asyncio.wait_for(
            async_generate_embedding(team, query, model=BK_EMBEDDING_MODEL),
            timeout=BK_QUERY_EMBEDDING_TIMEOUT,
        )
        embedding = response.embedding
        _capture_query_embedding(team.id, response, trace)
    except Exception:
        logger.warning("bk_query_embedding_failed", team_id=team.id, exc_info=True)
    return await database_sync_to_async(search_knowledge, thread_sensitive=False)(
        team.id,
        query,
        limit=limit,
        use_semantic=embedding is not None,
        query_embedding=embedding,
        trace=trace,
        usage_team_id=usage_team_id,
    )


_RERANK_CHUNK_ID_PATTERN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_RERANK_SYSTEM_PROMPT = """You rerank knowledge-base search results for relevance to a user query.
Return ONLY chunk_id UUIDs in order from most to least relevant, one UUID per line.
Do not include any other text."""


def _build_rerank_user_prompt(query: str, results: list[KnowledgeSearchResult]) -> str:
    lines = [f"Query: {query}", "", "Candidates:"]
    for index, result in enumerate(results, start=1):
        snippet = result.content[:BK_RERANK_SNIPPET_CHARS]
        lines.append(
            f"{index}. chunk_id={result.chunk_id} document={result.document_title!r} heading={result.heading_path!r}"
        )
        lines.append(f"   {snippet}")
    lines.extend(["", "Most relevant chunk_ids first, one per line:"])
    return "\n".join(lines)


def _parse_reranked_chunk_ids(response_text: str, valid_ids: set[UUID]) -> list[UUID] | None:
    parsed: list[UUID] = []
    seen: set[UUID] = set()
    for match in _RERANK_CHUNK_ID_PATTERN.finditer(response_text):
        chunk_id = UUID(match.group())
        if chunk_id not in valid_ids or chunk_id in seen:
            continue
        parsed.append(chunk_id)
        seen.add(chunk_id)
    if not parsed:
        return None
    return parsed


def rerank_chunks(
    team: Team,
    query: str,
    results: list[KnowledgeSearchResult],
    *,
    top_k: int,
    trace: RetrievalTrace,
    timeout: httpx.Timeout = BK_RERANK_TIMEOUT,
    max_retries: int = BK_RERANK_MAX_RETRIES,
) -> list[KnowledgeSearchResult]:
    """
    Listwise LLM rerank over BK search candidates. On any model/parse failure,
    returns the input order (RRF order from ``search_knowledge``) trimmed to
    ``top_k``.

    ``timeout`` applies to each attempt, so the worst case is ``timeout`` times
    ``max_retries + 1``. A caller with a request deadline passes a budget below it.
    """
    if not results:
        return []

    top_k = max(1, top_k)
    original_order = results
    if len(results) == 1:
        return original_order[:top_k]

    if not team.organization.is_ai_data_processing_approved:
        return original_order[:top_k]

    valid_ids = {result.chunk_id for result in results}
    id_to_result = {result.chunk_id: result for result in results}

    try:
        client = build_anthropic_client(
            ai_product=llm_telemetry.BK_AI_PRODUCT,
            trace_id=trace.trace_id,
            distinct_id=team_distinct_id(team.id),
            team_id=team.id,
            properties={"ai_feature": llm_telemetry.RETRIEVAL_RERANK_FEATURE, "surface": trace.surface},
        )
        with client.with_options(timeout=timeout, max_retries=max_retries) as bounded:
            response = bounded.messages.create(
                model=BK_RERANK_MODEL,
                max_tokens=1024,
                system=_RERANK_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": _build_rerank_user_prompt(query, results)}],
                # Prompts and outputs contain customer content, so only token counts reach analytics.
                extra_headers={"X-PostHog-Billable": "false", "X-PostHog-Privacy-Mode": "true"},
            )
        content = "".join(block.text for block in response.content if block.type == "text")
        ranked_ids = _parse_reranked_chunk_ids(content, valid_ids)
        if ranked_ids is None:
            return original_order[:top_k]

        ranked_set = set(ranked_ids)
        for result in original_order:
            if result.chunk_id not in ranked_set:
                ranked_ids.append(result.chunk_id)

        reranked = [id_to_result[chunk_id] for chunk_id in ranked_ids]
        return reranked[:top_k]
    except Exception:
        logger.warning("bk_rerank_failed", team_id=team.id, exc_info=True)
        return original_order[:top_k]


# ---------------------------------------------------------------------------
# Drill-down: wider context window for a single document
# ---------------------------------------------------------------------------


@with_team_scope(canonical=True)
def get_document_window(
    team_id: int,
    document_id: UUID,
    center_ordinal: int,
    *,
    radius: int = BK_DRILLDOWN_DEFAULT_RADIUS,
    library_id: UUID | None = None,
) -> list[KnowledgeSearchResult]:
    """
    Return a contiguous span of chunks from one document, centered on
    ``center_ordinal``. Reuses the exact same safety filters as
    ``search_knowledge`` so drill-down can never surface content that search
    wouldn't return.
    """
    radius = max(0, min(radius, BK_DRILLDOWN_MAX_RADIUS))
    center_ordinal = max(0, center_ordinal)
    low = max(0, center_ordinal - radius)
    high = center_ordinal + radius

    chunks = (
        _safe_chunks_qs(team_id, library_id=library_id)
        .filter(document_id=document_id, ordinal__gte=low, ordinal__lte=high)
        .select_related("source", "document")
        .only(
            "id",
            "source_id",
            "document_id",
            "heading_path",
            "ordinal",
            "content",
            "source__name",
            "source__source_type",
            "source__is_generated",
            "document__title",
            "document__url",
        )
        .order_by("ordinal")
    )

    return [_result_from_chunk(c) for c in chunks]


@with_team_scope(canonical=True)
def get_chunks_by_ids(team_id: int, chunk_ids: list[UUID]) -> list[KnowledgeSearchResult]:
    """
    Rehydrate full chunk content + source context for a set of chunk ids,
    preserving the order of ``chunk_ids`` and dropping any id that no longer
    resolves (unsafe/tombstoned/deleted). Applies the same safety filters as
    ``search_knowledge``.

    Lets callers pass chunk ids across a process/serialization boundary (e.g.
    between Temporal activities) and re-fetch content on demand — deterministic
    retrieval — instead of shipping the content itself through workflow history.
    """
    if not chunk_ids:
        return []

    chunks = (
        _safe_chunks_qs(team_id)
        .filter(id__in=chunk_ids)
        .select_related("source", "document")
        .only(
            "id",
            "source_id",
            "document_id",
            "heading_path",
            "ordinal",
            "content",
            "source__name",
            "source__source_type",
            "source__is_generated",
            "document__title",
            "document__url",
        )
    )
    by_id = {c.id: c for c in chunks}
    return [_result_from_chunk(c) for chunk_id in chunk_ids if (c := by_id.get(chunk_id)) is not None]


# ---------------------------------------------------------------------------
# Background-refresh coordinator helpers (cross-team)
#
# These run inside Temporal activities — never request handlers — so they
# deliberately scan across teams via `.unscoped()`. Each returns plain data
# (ids, strings, ints) so nothing heavy crosses the Temporal boundary.
# ---------------------------------------------------------------------------

# Bound how much one coordinator pass touches so a large backlog can't blow up
# a single workflow run; the hourly cadence drains the rest on later passes.
DUE_SOURCES_SCAN_CAP = 500
# Count cap for one classification pass. Memory is bounded separately: a file
# can be as large as the upload cap, so a fixed count of those would not fit.
PENDING_CLASSIFICATION_SCAN_CAP = 50
# Resident document text one coordinator pass may load, for classification and
# embedding. A document bigger than this still goes through alone, so it is not
# stuck behind the budget. The count caps still apply.
COORDINATOR_PASS_CONTENT_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class PendingDocument:
    """A document awaiting safety classification."""

    team_id: int
    document_id: UUID
    source_id: UUID
    source_type: str
    content: str
    # Version token of `content` at the moment it was read for classification.
    # The verdict write is gated on this still matching, so a concurrent refresh
    # that swaps the content (crawl upsert keeps the same document_id) can't
    # have a stale verdict applied to the new content. See `set_document_safety`.
    content_hash: str


def list_due_refresh_sources(
    *,
    now: datetime.datetime | None = None,
    limit: int = DUE_SOURCES_SCAN_CAP,
) -> list[tuple[int, UUID, str]]:
    """
    Return ``(team_id, source_id, host)`` for URL sources whose refresh is due.

    Due = a non-``manual`` ``refresh_interval`` AND (never refreshed OR
    ``last_refresh_at`` older than that interval). PROCESSING sources are
    skipped (a refresh is already running). Cross-team — coordinator only.

    ``host`` is the source URL's hostname (``""`` if unparseable); the
    coordinator uses it to avoid hitting one origin from several refreshes at
    once (the per-crawl semaphore only bounds a single source's fetches).
    """
    now = now or timezone.now()
    due: list[tuple[int, UUID, str]] = []
    for interval, delta in REFRESH_INTERVAL_TIMEDELTAS.items():
        remaining = limit - len(due)
        if remaining <= 0:
            break
        cutoff = now - delta
        rows = (
            KnowledgeSource.objects.unscoped()
            .filter(source_type=SourceType.URL, refresh_interval=interval)
            .exclude(status=SourceStatus.PROCESSING)
            .filter(Q(last_refresh_at__isnull=True) | Q(last_refresh_at__lte=cutoff))
            .values_list("team_id", "id", "source_url", "crawl_mode")[:remaining]
        )
        due.extend(
            (team_id, source_id, _refresh_host_key(source_id, url, crawl_mode))
            for team_id, source_id, url, crawl_mode in rows
        )
    return due


def _refresh_host_key(source_id: UUID, url: str | None, crawl_mode: str) -> str:
    # Notion limits requests for each integration token, not for the host, so Notion sources
    # do not wait for each other.
    if crawl_mode == CrawlMode.NOTION:
        return f"notion:{source_id}"
    return urlsplit(url or "").hostname or ""


def _content_num_bytes() -> Func:
    return Func(F("content"), function="octet_length", output_field=BigIntegerField())


def _ids_within_byte_budget(sized_ids: list[tuple[UUID, int]], budget: int) -> list[UUID]:
    """Keep leading ids until the next one would pass the budget.

    The first id always stays, so a document larger than the budget still moves.
    """
    chosen: list[UUID] = []
    total = 0
    for doc_id, size in sized_ids:
        nbytes = size or 0
        if chosen and total + nbytes > budget:
            break
        chosen.append(doc_id)
        total += nbytes
    return chosen


def _page_has_more(*, fetched: int, chosen: int, limit: int) -> bool:
    """True when this page is not the end of the queue.

    A full candidate page may have rows past `limit`. A byte budget that keeps
    only a prefix leaves the rest of this page for the next pass.
    """
    return fetched >= limit or chosen < fetched


def load_documents_pending_classification(
    *,
    limit: int = PENDING_CLASSIFICATION_SCAN_CAP,
    exclude_ids: list[UUID] | None = None,
) -> tuple[list[PendingDocument], bool]:
    """
    Return documents whose ``safety_verdict`` is still ``unknown``.

    Only live (non-tombstoned) docs are worth classifying. Cross-team —
    coordinator only. New / content-changed docs are the only ones that reach
    ``unknown``, so classification cost stays linear with changes.

    Docs are only returned for orgs that approved AI data processing — we must
    not send their content to an LLM otherwise. Non-approved orgs' docs stay
    ``unknown`` (and therefore excluded from search — fail closed).

    Docs that have already burned ``CLASSIFY_MAX_ATTEMPTS`` passes without a
    verdict are skipped: the classifier fails closed, so they stay ``unknown``
    (excluded) but we stop re-queuing them so a permanently-unclassifiable doc
    (e.g. content that always trips the model's own safety filter) can't loop
    forever.
    """
    # The classifier inspects the whole document, but we cap how much we pull
    # into memory per doc at CLASSIFY_MAX_TOTAL_CHARS + 1. The classifier
    # fails closed on anything longer than the cap, and the +1 lets it detect
    # that the content was truncated here without a second length round-trip.
    # Lengths are loaded first so a pass stops at COORDINATOR_PASS_CONTENT_BYTES
    # instead of materializing `limit` max-size documents.
    pending = KnowledgeDocument.objects.unscoped().filter(
        safety_verdict=SafetyVerdict.UNKNOWN,
        tombstoned_at__isnull=True,
        classification_attempts__lt=CLASSIFY_MAX_ATTEMPTS,
        team__organization__is_ai_data_processing_approved=True,
    )
    # Empty NOT IN is invalid SQL. Skip the clause when this run has tried nothing yet.
    if exclude_ids:
        pending = pending.exclude(id__in=exclude_ids)
    sized = list(
        pending.annotate(content_bytes=_content_num_bytes())
        .order_by("classification_attempts", "id")
        .values_list("id", "content_bytes")[:limit]
    )
    chosen = _ids_within_byte_budget(sized, COORDINATOR_PASS_CONTENT_BYTES)
    has_more = _page_has_more(fetched=len(sized), chosen=len(chosen), limit=limit)
    if not chosen:
        return [], False
    rows = (
        pending.filter(id__in=chosen)
        .annotate(content_capped=Substr("content", 1, CLASSIFY_MAX_TOTAL_CHARS + 1))
        .values_list("team_id", "id", "source_id", "source__source_type", "content_capped", "content_hash")
    )
    by_id = {
        doc_id: PendingDocument(
            team_id=team_id,
            document_id=doc_id,
            source_id=source_id,
            source_type=source_type,
            content=content,
            content_hash=content_hash,
        )
        for team_id, doc_id, source_id, source_type, content, content_hash in rows
    }
    return [by_id[doc_id] for doc_id in chosen if doc_id in by_id], has_more


def list_documents_pending_classification(
    *,
    limit: int = PENDING_CLASSIFICATION_SCAN_CAP,
    exclude_ids: list[UUID] | None = None,
) -> list[PendingDocument]:
    documents, _has_more = load_documents_pending_classification(limit=limit, exclude_ids=exclude_ids)
    return documents


def record_classification_attempts(docs: list[PendingDocument]) -> None:
    """Count a classification pass before the model runs.

    A pass that dies in the activity writes no verdict. The document would stay
    at zero attempts and stay first in the queue on every later run.
    """
    for doc in docs:
        KnowledgeDocument.objects.unscoped().filter(
            team_id=doc.team_id,
            id=doc.document_id,
            content_hash=doc.content_hash,
            safety_verdict=SafetyVerdict.UNKNOWN,
        ).update(
            classification_attempts=F("classification_attempts") + 1,
            updated_at=timezone.now(),
        )


@with_team_scope(canonical=True)
def set_document_safety(
    *,
    team_id: int,
    document_id: UUID,
    verdict: str,
    content_hash: str,
    reason: str = "",
    attempt_already_recorded: bool = False,
) -> None:
    """
    Persist a classifier outcome on a single document (team-scoped write).

    A definitive ``safe`` / ``unsafe`` verdict is stored and the attempt
    counter reset. An ``unknown`` outcome means the classifier could not get a
    trustworthy verdict (model block, error, exhaustion, oversized doc): we
    leave ``safety_verdict`` as ``unknown`` (still excluded from search — fail
    closed) and only bump ``classification_attempts`` so the coordinator stops
    re-queuing it once it has retried enough times.

    Both writes are gated on ``content_hash`` (the version of the content that
    was actually classified) AND ``safety_verdict=unknown``. A crawl refresh
    keeps the same ``document_id`` while replacing the content and resetting the
    verdict to ``unknown`` with a new hash, so without this guard an attacker
    could have benign content classified, swap in a prompt-injection payload
    mid-flight, and have the stale ``safe`` verdict land on the new chunks. The
    guard makes the write a no-op whenever the content changed under us — the
    new content stays ``unknown`` (excluded) and is re-classified next pass.
    """
    base = KnowledgeDocument.objects.filter(
        team_id=team_id,
        id=document_id,
        content_hash=content_hash,
        safety_verdict=SafetyVerdict.UNKNOWN,
    )
    if verdict == SafetyVerdict.UNKNOWN:
        if not attempt_already_recorded:
            base.update(
                classification_attempts=F("classification_attempts") + 1,
                updated_at=timezone.now(),
            )
        return
    base.update(
        safety_verdict=verdict,
        safety_reason=reason[:1000],
        classification_attempts=0,
        updated_at=timezone.now(),
    )


def sweep_tombstoned_documents(*, older_than: datetime.timedelta = datetime.timedelta(days=7)) -> int:
    """
    Hard-delete documents tombstoned longer than ``older_than``.

    Chunks were already deleted when the doc was tombstoned; this reclaims the
    doc rows. Returns the number of documents deleted. Cross-team — coordinator
    only.
    """
    cutoff = timezone.now() - older_than
    deleted, _ = (
        KnowledgeDocument.objects.unscoped().filter(tombstoned_at__isnull=False, tombstoned_at__lt=cutoff).delete()
    )
    return deleted


# ---------------------------------------------------------------------------
# Embedding-pipeline coordinator helpers (cross-team)
#
# Like the classification helpers above, these run inside Temporal activities
# and scan across teams via `.unscoped()`. They only read/write Postgres; the
# actual produce-to-Kafka and ClickHouse presence check live in the coordinator
# activity so this module stays free of Kafka / ClickHouse dependencies.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChunkToEmbed:
    chunk_id: UUID
    content: str


@dataclass(frozen=True)
class DocumentToEmbed:
    """A SAFE document whose chunks need producing to the embedding pipeline."""

    team_id: int
    document_id: UUID
    source_id: UUID
    source_type: str
    # The embedding row `timestamp`. Young docs use the stable `created_at` so
    # a re-emit of the same chunk_id collapses onto one ClickHouse sort key /
    # partition instead of duplicating under a later `toDate(timestamp)`.
    # Old docs (created_at older than EMBEDDING_STABLE_TS_MAX_AGE) and the
    # TTL-refresh path use `now()` so the row survives until the refresh cron
    # fires, instead of expiring under `TTL timestamp + 3 MONTH` first. The
    # extra row is correctness-safe via the read-path re-join.
    timestamp: datetime.datetime
    chunks: list[ChunkToEmbed]


@dataclass(frozen=True)
class EmittedDocument:
    """An already-emitted SAFE document, for ClickHouse-presence reconciliation."""

    team_id: int
    document_id: UUID
    chunk_ids: list[UUID]


def _embeddable_documents_qs() -> QuerySet[KnowledgeDocument]:
    """Base queryset of docs eligible to be embedded: SAFE, live, READY source,
    and an org that approved AI data processing (we must not send content to the
    embedding service otherwise — same gate as classification). Cross-team.

    Zero-chunk docs are excluded: there's nothing to embed, and letting one
    through would loop forever — emit stamps it with no produce, then
    reconciliation finds no vectors in ClickHouse and clears the stamp, putting
    it right back in the pending queue. A SAFE doc with no chunks is unlikely but
    reachable (e.g. whitespace-only content), so we filter it out at the source.
    """
    return (
        KnowledgeDocument.objects.unscoped()
        .filter(
            safety_verdict=SafetyVerdict.SAFE,
            tombstoned_at__isnull=True,
            source__status=SourceStatus.READY,
            team__organization__is_ai_data_processing_approved=True,
        )
        .filter(Exists(KnowledgeChunk.objects.unscoped().filter(document_id=OuterRef("pk"))))
    )


def _chunks_to_embed_by_document(document_ids: list[UUID]) -> dict[UUID, list[ChunkToEmbed]]:
    """Load chunk content for many docs in ONE query, grouped by document_id and
    ordered by ordinal within each doc. Avoids an N+1 (one query per pending
    doc). Cross-team."""
    by_doc: dict[UUID, list[ChunkToEmbed]] = defaultdict(list)
    for document_id, chunk_id, content in (
        KnowledgeChunk.objects.unscoped()
        .filter(document_id__in=document_ids)
        .order_by("document_id", "ordinal")
        .values_list("document_id", "id", "content")
    ):
        by_doc[document_id].append(ChunkToEmbed(chunk_id=chunk_id, content=content))
    return by_doc


def _chunk_ids_by_document(document_ids: list[UUID]) -> dict[UUID, list[UUID]]:
    """Load chunk ids for many docs in ONE query, grouped by document_id. Avoids
    an N+1 in reconciliation. Cross-team."""
    by_doc: dict[UUID, list[UUID]] = defaultdict(list)
    for document_id, chunk_id in (
        KnowledgeChunk.objects.unscoped().filter(document_id__in=document_ids).values_list("document_id", "id")
    ):
        by_doc[document_id].append(chunk_id)
    return by_doc


def load_documents_pending_embedding(
    *,
    limit: int = PENDING_EMBEDDING_SCAN_CAP,
    exclude_ids: list[UUID] | None = None,
) -> tuple[list[DocumentToEmbed], bool]:
    """
    Return SAFE documents that have not yet had their chunks produced to the
    embedding pipeline (``embeddings_emitted_at IS NULL``).

    Bounded by ``limit`` and ``COORDINATOR_PASS_CONTENT_BYTES`` (loads chunk
    content per doc into memory, same rationale as
    ``list_documents_pending_classification``). The first post-deploy pass
    backfills every existing SAFE doc across all teams, so the cap is what lets
    the hourly coordinator drain that over many passes. Cross-team. Coordinator
    only.

    Timestamp strategy: young docs use the stable ``created_at`` so a re-emit
    collapses onto one ClickHouse sort key. Old docs (``created_at`` older than
    ``EMBEDDING_STABLE_TS_MAX_AGE``) use ``now()``: a stable timestamp is only
    safe if the row survives until the TTL-refresh cron re-emits the doc at
    ``emitted_at + EMBEDDING_TTL_REFRESH_WINDOW`` — beyond the max age the row
    would expire first (in the worst case it lands already expired,
    reconciliation re-nulls it, and the next pass re-emits with ``created_at``
    again: a token-burning loop while the doc silently serves FTS-only forever).
    """
    now = timezone.now()
    ttl_cutoff = now - EMBEDDING_STABLE_TS_MAX_AGE
    pending = _embeddable_documents_qs().filter(embeddings_emitted_at__isnull=True)
    # Empty NOT IN is invalid SQL. Skip the clause when this run has failed nothing yet.
    if exclude_ids:
        pending = pending.exclude(id__in=exclude_ids)
    # Stable id order so a doc stamped by this chunk is not selected again,
    # and the next chunk continues past it.
    sized = list(
        pending.annotate(content_bytes=_content_num_bytes()).order_by("id").values_list("id", "content_bytes")[:limit]
    )
    chosen = _ids_within_byte_budget(sized, COORDINATOR_PASS_CONTENT_BYTES)
    has_more = _page_has_more(fetched=len(sized), chosen=len(chosen), limit=limit)
    if not chosen:
        return [], False
    rows = {
        document_id: (team_id, document_id, source_id, source_type, created_at)
        for team_id, document_id, source_id, source_type, created_at in pending.filter(id__in=chosen).values_list(
            "team_id", "id", "source_id", "source__source_type", "created_at"
        )
    }
    ordered = [rows[document_id] for document_id in chosen if document_id in rows]
    chunks_by_doc = _chunks_to_embed_by_document([document_id for _team_id, document_id, *_rest in ordered])
    documents = [
        DocumentToEmbed(
            team_id=team_id,
            document_id=document_id,
            source_id=source_id,
            source_type=source_type,
            timestamp=now if created_at < ttl_cutoff else created_at,
            chunks=chunks_by_doc.get(document_id, []),
        )
        for team_id, document_id, source_id, source_type, created_at in ordered
    ]
    return documents, has_more


def list_documents_pending_embedding(
    *,
    limit: int = PENDING_EMBEDDING_SCAN_CAP,
    exclude_ids: list[UUID] | None = None,
) -> list[DocumentToEmbed]:
    documents, _has_more = load_documents_pending_embedding(limit=limit, exclude_ids=exclude_ids)
    return documents


def list_documents_for_embedding_reconciliation(
    *,
    now: datetime.datetime | None = None,
    grace: datetime.timedelta = RECONCILE_EMBEDDING_GRACE,
    limit: int = RECONCILE_EMBEDDING_SCAN_CAP,
) -> list[EmittedDocument]:
    """
    Return already-emitted SAFE docs (oldest first) whose vectors should by now
    be in ClickHouse, so the coordinator can re-verify they actually landed.

    ``embeddings_emitted_at`` only means "produced to Kafka", not "present in
    ClickHouse": a transient produce failure that did NOT raise, or a worker
    that dropped the message, leaves a SAFE doc permanently serving FTS-only.
    The grace window skips docs whose vectors are merely still in flight.
    Cross-team — coordinator only.
    """
    now = now or timezone.now()
    cutoff = now - grace
    rows = list(
        _embeddable_documents_qs()
        .filter(embeddings_emitted_at__isnull=False, embeddings_emitted_at__lt=cutoff)
        .order_by("embeddings_emitted_at")
        .values_list("team_id", "id")[:limit]
    )
    chunk_ids_by_doc = _chunk_ids_by_document([document_id for _team_id, document_id in rows])
    return [
        EmittedDocument(
            team_id=team_id,
            document_id=document_id,
            chunk_ids=chunk_ids_by_doc.get(document_id, []),
        )
        for team_id, document_id in rows
    ]


def list_documents_for_embedding_refresh(
    *,
    now: datetime.datetime | None = None,
    window: datetime.timedelta = EMBEDDING_TTL_REFRESH_WINDOW,
    limit: int = REEMIT_EMBEDDING_SCAN_CAP,
    exclude_ids: list[UUID] | None = None,
) -> list[DocumentToEmbed]:
    """
    Return already-emitted SAFE docs (oldest-emitted first) whose vectors are
    aging toward the 3-month ClickHouse TTL, so their chunks can be re-emitted
    before the rows expire and the doc silently drops to FTS-only.

    The returned ``DocumentToEmbed.timestamp`` is ``now`` (NOT the doc's
    ``created_at``): the shared table TTLs on the embedding row ``timestamp``,
    so the re-emit must carry a fresh timestamp to actually reset the clock —
    re-emitting under the old ``created_at`` would land an already-/soon-expired
    row and keep losing vectors. The extra row this creates is correctness-safe:
    the read path always re-joins to Postgres and dedups candidates by chunk_id.
    Cross-team — coordinator only.
    """
    now = now or timezone.now()
    cutoff = now - window
    pending = _embeddable_documents_qs().filter(embeddings_emitted_at__isnull=False, embeddings_emitted_at__lt=cutoff)
    if exclude_ids:
        pending = pending.exclude(id__in=exclude_ids)
    sized = list(
        pending.annotate(content_bytes=_content_num_bytes())
        .order_by("embeddings_emitted_at")
        .values_list("id", "content_bytes")[:limit]
    )
    chosen = _ids_within_byte_budget(sized, COORDINATOR_PASS_CONTENT_BYTES)
    if not chosen:
        return []
    rows = {
        document_id: (team_id, document_id, source_id, source_type)
        for team_id, document_id, source_id, source_type in pending.filter(id__in=chosen).values_list(
            "team_id", "id", "source_id", "source__source_type"
        )
    }
    ordered = [rows[document_id] for document_id in chosen if document_id in rows]
    chunks_by_doc = _chunks_to_embed_by_document([document_id for _team_id, document_id, *_rest in ordered])
    return [
        DocumentToEmbed(
            team_id=team_id,
            document_id=document_id,
            source_id=source_id,
            source_type=source_type,
            timestamp=now,
            chunks=chunks_by_doc.get(document_id, []),
        )
        for team_id, document_id, source_id, source_type in ordered
    ]


@with_team_scope(canonical=True)
def mark_document_embeddings_emitted(*, team_id: int, document_id: UUID) -> None:
    """
    Stamp ``embeddings_emitted_at`` after a successful produce.

    Gated on the doc still being SAFE and unstamped: a concurrent content change
    resets the verdict to ``unknown`` and the stamp to NULL, and we must never
    mark that new (unembedded) content as emitted. The guard makes this a no-op
    in that race, so the new content is re-embedded on a later pass.
    """
    KnowledgeDocument.objects.filter(
        team_id=team_id,
        id=document_id,
        safety_verdict=SafetyVerdict.SAFE,
        embeddings_emitted_at__isnull=True,
    ).update(embeddings_emitted_at=timezone.now(), updated_at=timezone.now())


@with_team_scope(canonical=True)
def restamp_document_embeddings_emitted(*, team_id: int, document_id: UUID) -> None:
    """
    Bump ``embeddings_emitted_at`` to now after a TTL-refresh re-emit.

    Unlike ``mark_document_embeddings_emitted`` (gated on NULL, for first
    emission), this re-stamps an ALREADY-stamped doc so it drops out of the
    refresh window for another full cycle. Still gated on the doc being SAFE
    AND already stamped: a content change that flipped it to ``unknown``
    mid-pass NULLs the stamp, and that new (unembedded) content must go through
    the normal pending-emit path rather than being re-stamped here.
    """
    KnowledgeDocument.objects.filter(
        team_id=team_id,
        id=document_id,
        safety_verdict=SafetyVerdict.SAFE,
        embeddings_emitted_at__isnull=False,
    ).update(embeddings_emitted_at=timezone.now(), updated_at=timezone.now())


@with_team_scope(canonical=True)
def clear_document_embeddings_emitted(*, team_id: int, document_id: UUID) -> None:
    """
    Reset the emission stamp to NULL so the next pending pass re-emits.

    Used by reconciliation when a doc's vectors never landed in ClickHouse.
    """
    KnowledgeDocument.objects.filter(team_id=team_id, id=document_id).update(
        embeddings_emitted_at=None, updated_at=timezone.now()
    )


# ---------------------------------------------------------------------------
# Knowledge gap suggestions
# ---------------------------------------------------------------------------

_GAP_NOISE_TOPICS = frozenset({"parse_failure"})


def _normalize_topic(topic: str) -> str:
    return topic.strip().lower()[:255]


def upsert_knowledge_gaps(
    team_id: int,
    ticket_id: str,
    topics: list[str],
    ticket_type: str = "",
    outcome: str = "",
) -> int:
    """Create one KnowledgeGapSuggestion per (ticket, normalized topic).

    Idempotent via the unique constraint — safe under Temporal activity retries.
    Returns the number of rows created (not the total including existing ones).
    """
    created_count = 0
    for raw_topic in topics:
        normalized = _normalize_topic(raw_topic)
        if not normalized or normalized in _GAP_NOISE_TOPICS:
            continue
        _, created = KnowledgeGapSuggestion.objects.for_team(team_id).get_or_create(
            team_id=team_id,
            ticket_id=ticket_id,
            normalized_topic=normalized,
            defaults={
                "topic": raw_topic.strip(),
                "ticket_type": ticket_type,
                "outcome": outcome,
            },
        )
        if created:
            created_count += 1
    return created_count


def list_gap_suggestions_for_ticket(
    team_id: int,
    ticket_id: str,
) -> QuerySet[KnowledgeGapSuggestion]:
    return KnowledgeGapSuggestion.objects.for_team(team_id).filter(ticket_id=ticket_id).order_by("-created_at")


@dataclass
class AggregatedGap:
    normalized_topic: str
    topic: str
    ticket_count: int


def aggregate_gap_suggestions(
    team_id: int,
    status: str = GapStatus.PENDING,
    limit: int = 50,
) -> list[AggregatedGap]:
    """Group pending gaps by normalized_topic, ranked by ticket count."""
    rows = (
        KnowledgeGapSuggestion.objects.for_team(team_id)
        .filter(status=status)
        .values("normalized_topic")
        .annotate(
            ticket_count=Count("ticket_id", distinct=True),
            representative_topic=Substr(Max("topic"), 1, 500),
        )
        .order_by("-ticket_count")[:limit]
    )
    return [
        AggregatedGap(
            normalized_topic=r["normalized_topic"],
            topic=r["representative_topic"],
            ticket_count=r["ticket_count"],
        )
        for r in rows
    ]


def set_gap_status(
    team_id: int,
    *,
    suggestion_id: UUID | None = None,
    normalized_topic: str | None = None,
    status: str,
    resolved_source_id: UUID | None = None,
    only_pending: bool = False,
) -> int:
    """Accept or dismiss gap suggestions. Returns updated row count.

    Pass suggestion_id for a single row, or normalized_topic to flip the whole
    cluster (all tickets with that topic). Set only_pending=True to restrict
    the update to rows still in PENDING status.
    """
    qs = KnowledgeGapSuggestion.objects.for_team(team_id)
    if suggestion_id is not None:
        qs = qs.filter(id=suggestion_id)
    elif normalized_topic is not None:
        qs = qs.filter(normalized_topic=normalized_topic)
    else:
        raise ValueError("One of suggestion_id or normalized_topic is required")

    if only_pending:
        qs = qs.filter(status=GapStatus.PENDING)

    update_kwargs: dict[str, object] = {"status": status}
    if resolved_source_id is not None:
        update_kwargs["resolved_source_id"] = resolved_source_id
    return qs.update(**update_kwargs)
