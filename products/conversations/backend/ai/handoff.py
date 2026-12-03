"""Which tickets the AI agent has handed to a teammate, and what it asks of them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from django.db import models
from django.db.models import CharField, Exists, F, Func, OuterRef, Q, QuerySet
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Left

from posthog.models.comment import Comment

from products.conversations.backend.ai.human_outcome import ai_drafts, inserted_draft_text
from products.conversations.backend.models.constants import Status
from products.conversations.backend.services.messages import public_ticket_message_context


class AiHandoffReason(models.TextChoices):
    REPLY_READY = "reply_ready", "Reply ready"
    QUESTION_READY = "question_ready", "Question ready"
    NEEDS_ANSWER = "needs_answer", "Needs your answer"


_RESULT_REASONS: dict[str, AiHandoffReason] = {
    "suggested": AiHandoffReason.REPLY_READY,
    "escalated_with_best": AiHandoffReason.REPLY_READY,
    "suggested_clarification": AiHandoffReason.QUESTION_READY,
    "escalated_with_findings": AiHandoffReason.NEEDS_ANSWER,
    "escalated_no_reply": AiHandoffReason.NEEDS_ANSWER,
    "blocked_unsafe_reply": AiHandoffReason.NEEDS_ANSWER,
}

HANDOFF_STATUSES = (Status.NEW, Status.OPEN)
NOTE_PREVIEW_MAX_CHARS = 300

_SECONDS_PRECISION = len("2026-01-01T00:00:00")


class _UtcIsoSeconds(Func):
    """A timestamp as `YYYY-MM-DDTHH:MM:SS` text in UTC, the leading part of `datetime.isoformat()`."""

    template = "to_char(%(expressions)s AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS')"
    output_field = CharField()


def handoff_reason(ai_triage: Mapping[str, Any] | None) -> AiHandoffReason | None:
    """What a finished AI run asks of a teammate, or None when it asks nothing."""
    if not ai_triage or ai_triage.get("status") != "done":
        return None
    result = ai_triage.get("result")
    if result == "persisted":
        # Runs recorded before `published` existed have no key. Their reply may have reached the customer.
        return AiHandoffReason.REPLY_READY if ai_triage.get("published") is False else None
    return _RESULT_REASONS.get(str(result))


def reason_q(reason: AiHandoffReason) -> Q:
    """The SQL form of `handoff_reason(ai_triage) == reason`."""
    results = [result for result, mapped in _RESULT_REASONS.items() if mapped == reason]
    reason_filter = Q(ai_triage__result__in=results)
    if reason == AiHandoffReason.REPLY_READY:
        reason_filter |= Q(ai_triage__result="persisted", ai_triage__published=False)
    return Q(ai_triage__status="done") & reason_filter


def filter_ai_handoffs(queryset: QuerySet, reasons: Iterable[AiHandoffReason | str] | None = None) -> QuerySet:
    """Keep tickets where the AI run is finished and no teammate has acted since.

    A handoff ends when a teammate replies publicly after the run, or the ticket leaves new/open.
    """
    wanted = [AiHandoffReason(reason) for reason in reasons] if reasons else list(AiHandoffReason)
    reasons_filter = Q()
    for reason in wanted:
        reasons_filter |= reason_q(reason)

    # `finished_at` is JSON text that the pipeline writes with `isoformat()` in UTC. The two sides
    # are compared as text, to the second. A cast to a timestamp fails the whole query on one
    # stored value that is not a real date, and text cannot fail.
    teammate_reply_since_run = (
        Comment.objects.filter(
            team_id=OuterRef("team_id"),
            scope="conversations_ticket",
            item_id=Cast(OuterRef("id"), output_field=CharField()),
            created_by_id__isnull=False,
        )
        # A deleted reply no longer shows on the ticket, so the ticket still waits for a teammate.
        .exclude(deleted=True)
        .filter(
            public_ticket_message_context(),
            ~Q(item_context__author_type="customer") | Q(item_context__author_type__isnull=True),
        )
        .annotate(created_at_text=_UtcIsoSeconds(F("created_at")))
        .filter(created_at_text__gt=OuterRef("ai_run_finished_at_text"))
    )

    return (
        queryset.filter(status__in=HANDOFF_STATUSES)
        .filter(reasons_filter)
        .annotate(
            ai_run_finished_at_text=Left(KeyTextTransform("finished_at", "ai_triage"), _SECONDS_PRECISION),
        )
        .filter(~Exists(teammate_reply_since_run))
    )


def latest_ai_note_previews(*, team_id: int, ticket_ids: Iterable[str]) -> dict[str, str]:
    """The text a teammate would send or read first from each ticket's latest AI note, keyed by ticket id."""
    # DISTINCT ON keeps one row per ticket in SQL, so a ticket with many AI runs costs the same as one.
    latest_notes = (
        ai_drafts(Comment.objects.filter(team_id=team_id, scope="conversations_ticket", item_id__in=list(ticket_ids)))
        .order_by("item_id", "-created_at", "-id")
        .distinct("item_id")
        .only("item_id", "content", "item_context")
    )
    previews: dict[str, str] = {}
    for note in latest_notes:
        text = (inserted_draft_text(note) or note.content or "").strip()
        if text:
            previews[str(note.item_id)] = text[:NOTE_PREVIEW_MAX_CHARS]
    return previews
