"""Sends each person's daily email of the messaging failures they were notified about."""

from datetime import UTC, date, datetime, time
from functools import partial
from urllib.parse import urlencode
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import structlog

from posthog.email import EmailMessage, is_email_available, single_line
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User

from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models.messaging_notices import MessagingFailureDigest, MessagingFailureDigestEntry
from products.workflows.backend.services.messaging_failure_notices import (
    DIGEST_CUTOFF,
    notice_text,
    still_wanted,
    sweep_enabled,
)
from products.workflows.backend.services.proposal_notifications import defanged

logger = structlog.get_logger(__name__)

TEMPLATE_NAME = "messaging_failure_digest"


def send_due_digests(now: datetime) -> int:
    if not sweep_enabled() or not is_email_available(with_absolute_urls=True):
        return 0
    utc = now.astimezone(UTC)
    due = Q(digest_date__lt=utc.date()) | (Q(digest_date=utc.date()) if utc.time() >= DIGEST_CUTOFF else Q())
    sent = 0
    for user_id in (
        MessagingFailureDigest.objects.filter(due, sent_at__isnull=True)
        .values_list("user_id", flat=True)
        .distinct()
        .order_by()
    ):
        try:
            with transaction.atomic():
                # Locks in date order, as a report does, so a report that is still adding an entry finishes first and
                # a second sender waits here and then finds the digests sent.
                digests = list(
                    MessagingFailureDigest.objects.select_for_update()
                    .filter(due, user_id=user_id, sent_at__isnull=True)
                    .order_by("digest_date")
                )
                # A run can reach a person after midnight, so the day is the claim's own.
                claimed_at = max(now, timezone.now())
                start_of_day = datetime.combine(claimed_at.astimezone(UTC).date(), time.min, tzinfo=UTC)
                # A person gets at most one email a UTC day, so a digest that falls due after today's email waits a day.
                if (
                    not digests
                    or MessagingFailureDigest.objects.filter(user_id=user_id, sent_at__gte=start_of_day).exists()
                ):
                    continue
                digest_ids = [digest.id for digest in digests]
                MessagingFailureDigest.objects.filter(user_id=user_id, id__in=digest_ids).update(sent_at=claimed_at)
                message = _digest_email(user_id, digests, claimed_at.astimezone(UTC).date())
                if message is None:
                    continue
                # Queued only once the claim commits, so a claim that rolls back sends nothing.
                transaction.on_commit(partial(_queue, message, user_id, digest_ids, claimed_at))
                sent += 1
        except Exception:
            # The claim rolls back, so the next run tries these digests again.
            capture_exception()
            logger.exception("messaging_failure_digest_send_failed", user_id=user_id)
    return sent


def _queue(message: EmailMessage, user_id: int, digest_ids: list[UUID], claimed_at: datetime) -> None:
    try:
        message.send()
    except Exception:
        # Releases the claim so the next run sends these digests, unless another run has claimed them since.
        MessagingFailureDigest.objects.filter(user_id=user_id, id__in=digest_ids, sent_at=claimed_at).update(
            sent_at=None
        )
        capture_exception()
        logger.exception("messaging_failure_digest_queue_failed", user_id=user_id)


def _digest_email(user_id: int, digests: list[MessagingFailureDigest], claim_day: date) -> EmailMessage | None:
    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None:
        return None
    latest = {
        entry.episode_id: entry
        for entry in MessagingFailureDigestEntry.objects.unscoped()
        .filter(digest__in=digests)
        .select_related("episode")
        .order_by("created_at")
    }
    entries = sorted(latest.values(), key=lambda entry: entry.created_at)
    teams = Team.objects.select_related("organization", "project").in_bulk({entry.team_id for entry in entries})
    wanted = still_wanted(user, teams.values(), {entry.episode.resource_id for entry in entries})
    kept = [
        (entry, wanted[(entry.team_id, entry.episode.resource_id)])
        for entry in entries
        if (entry.team_id, entry.episode.resource_id) in wanted
    ]
    if not kept:
        return None
    items = [_item(entry, project_name) for entry, project_name in kept]
    message = EmailMessage(
        # A person has at most one claim a UTC day, so the key names one email, and MessagingRecord stops a second
        # queue under the same key from sending it again.
        campaign_key=f"{TEMPLATE_NAME}_{user.id}_{claim_day.isoformat()}",
        template_name=TEMPLATE_NAME,
        # SMTP refuses a subject with a line break, which a saved workflow name can hold.
        subject=single_line(items[0]["title"] if len(items) == 1 else f"{items[0]['title']} and {len(items) - 1} more"),
        template_context={"entries": items},
        track_clicks=True,
    )
    message.add_user_recipient(user)
    return message


def _item(entry: MessagingFailureDigestEntry, project_name: str) -> dict[str, str]:
    text = notice_text(
        kind=MessagingFailureKind(entry.kind),
        resource_name=entry.resource_name,
        failed=entry.failed,
        total=entry.total,
        window_hours=entry.window_hours,
    )
    tags = urlencode(
        {"utm_source": "posthog", "utm_medium": "email", "utm_campaign": TEMPLATE_NAME, "utm_content": entry.kind}
    )
    separator = "&" if "?" in entry.fix_url else "?"
    return {
        "title": defanged(text.title),
        "summary": text.summary,
        "project": defanged(project_name),
        "fix_url": f"{entry.fix_url}{separator}{tags}",
    }
