from datetime import UTC, date, datetime, time
from functools import partial
from urllib.parse import urlencode
from uuid import UUID

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

import structlog

from posthog.email import EmailMessage, is_email_available, single_line
from posthog.exceptions_capture import capture_exception
from posthog.models import User
from posthog.utils import absolute_uri

from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models.messaging_notices import MessagingFailureDigestEntry
from products.workflows.backend.services.messaging_failure_notices import (
    DIGEST_CUTOFF,
    notice_text,
    still_wanted,
    sweep_enabled,
)
from products.workflows.backend.services.proposal_notifications import defanged

logger = structlog.get_logger(__name__)

TEMPLATE_NAME = "messaging_failure_digest"


def _fix_url(entry: MessagingFailureDigestEntry, kind: MessagingFailureKind) -> str:
    match kind:
        case MessagingFailureKind.WORKFLOW_FAILING:
            return absolute_uri(f"/project/{entry.source_team_id}/workflows/{entry.episode.resource_id}/invocations")


def _item(entry: MessagingFailureDigestEntry, project_name: str) -> dict[str, str]:
    kind = MessagingFailureKind(entry.kind)
    text = notice_text(
        kind=kind,
        resource_name=entry.resource_name,
        failed=entry.failed,
        total=entry.total,
        window_hours=entry.window_hours,
    )
    tags = urlencode(
        {"utm_source": "posthog", "utm_medium": "email", "utm_campaign": TEMPLATE_NAME, "utm_content": entry.kind}
    )
    base_url = _fix_url(entry, kind)
    separator = "&" if "?" in base_url else "?"
    return {
        "title": defanged(text.title),
        "summary": text.summary,
        "project": defanged(project_name),
        "fix_url": f"{base_url}{separator}{tags}",
    }


def _digest_email(user_id: int, entries: list[MessagingFailureDigestEntry], claim_day: date) -> EmailMessage | None:
    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None or user.is_email_verified is False:
        return None
    latest = {entry.episode_id: entry for entry in sorted(entries, key=lambda entry: entry.created_at)}
    deduped = sorted(latest.values(), key=lambda entry: entry.created_at)
    wanted = still_wanted(user, deduped)
    kept = [
        (entry, wanted[(entry.source_team_id, entry.episode.resource_id)])
        for entry in deduped
        if (entry.source_team_id, entry.episode.resource_id) in wanted
    ]
    if not kept:
        return None
    items = [_item(entry, project_name) for entry, project_name in kept]
    message = EmailMessage(
        campaign_key=f"{TEMPLATE_NAME}_{user.id}_{claim_day.isoformat()}",
        template_name=TEMPLATE_NAME,
        subject=single_line(items[0]["title"] if len(items) == 1 else f"{items[0]['title']} and {len(items) - 1} more"),
        template_context={"entries": items},
        track_clicks=True,
    )
    message.add_user_recipient(user)
    return message


def _user_entries(user_id: int, entry_ids: list[UUID]) -> QuerySet[MessagingFailureDigestEntry]:
    # nosemgrep: idor-lookup-without-team -- cross-project per-user digest; ids were locked for this user_id.
    return MessagingFailureDigestEntry.objects.unscoped().filter(user_id=user_id, id__in=entry_ids)


def _queue(message: EmailMessage, user_id: int, entry_ids: list[UUID], claimed_at: datetime) -> None:
    try:
        message.send()
    except Exception:
        _user_entries(user_id, entry_ids).filter(sent_at=claimed_at).update(sent_at=None)
        capture_exception()
        logger.exception("messaging_failure_digest_queue_failed", user_id=user_id)
    else:
        _user_entries(user_id, entry_ids).filter(sent_at=claimed_at).update(
            resource_name="", fix_url="", failed=None, total=None
        )


def _send_for_user(user_id: int, due: Q, now: datetime) -> bool:
    with transaction.atomic():
        # Lock only the digest entry rows so this never contends with report_failure locking episodes.
        entries = list(
            MessagingFailureDigestEntry.objects.unscoped()
            .select_for_update(of=("self",))
            .filter(due, user_id=user_id, sent_at__isnull=True)
            .select_related("episode")
            .order_by("id")
        )
        if not entries:
            return False
        claimed_at = max(now, timezone.now())
        claim_day = claimed_at.astimezone(UTC).date()
        start_of_day = datetime.combine(claim_day, time.min, tzinfo=UTC)
        if MessagingFailureDigestEntry.objects.unscoped().filter(user_id=user_id, sent_at__gte=start_of_day).exists():
            return False
        entry_ids = [entry.id for entry in entries]
        message = _digest_email(user_id, entries, claim_day)
        if message is None:
            _user_entries(user_id, entry_ids).delete()
            return False
        _user_entries(user_id, entry_ids).update(sent_at=claimed_at)
        transaction.on_commit(partial(_queue, message, user_id, entry_ids, claimed_at))
        return True


def send_due_digests(now: datetime) -> int:
    if not sweep_enabled() or not is_email_available(with_absolute_urls=True):
        return 0
    utc = now.astimezone(UTC)
    due = Q(digest_date__lte=utc.date()) if utc.time() >= DIGEST_CUTOFF else Q(digest_date__lt=utc.date())
    sent = 0
    for user_id in (
        MessagingFailureDigestEntry.objects.unscoped()
        .filter(due, sent_at__isnull=True)
        .values_list("user_id", flat=True)
        .distinct()
        .order_by()
    ):
        try:
            if _send_for_user(user_id, due, now):
                sent += 1
        except Exception:
            capture_exception()
            logger.exception("messaging_failure_digest_send_failed", user_id=user_id)
    return sent
