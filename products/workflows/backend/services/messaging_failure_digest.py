"""Sends each person's daily email of the messaging failures they were notified about."""

from datetime import UTC, datetime
from urllib.parse import urlencode

from django.db import transaction
from django.db.models import Q

import structlog

from posthog.email import EmailMessage, is_email_available, single_line
from posthog.exceptions_capture import capture_exception
from posthog.models import Team, User

from products.workflows.backend.facade.enums import MessagingFailureKind
from products.workflows.backend.models.messaging_notices import MessagingFailureDigest, MessagingFailureDigestEntry
from products.workflows.backend.services.messaging_failure_notices import DIGEST_CUTOFF, notice_text, still_wanted
from products.workflows.backend.services.proposal_notifications import defanged

logger = structlog.get_logger(__name__)

TEMPLATE_NAME = "messaging_failure_digest"


def send_due_digests(now: datetime) -> int:
    if not is_email_available(with_absolute_urls=True):
        return 0
    utc = now.astimezone(UTC)
    due = Q(digest_date__lt=utc.date()) | (Q(digest_date=utc.date()) if utc.time() >= DIGEST_CUTOFF else Q())
    sent = 0
    failed: set[str] = set()
    while True:
        digest: MessagingFailureDigest | None = None
        try:
            with transaction.atomic():
                # A report that is still adding an entry holds the row, so this run skips it and the next run sends it.
                digest = (
                    MessagingFailureDigest.objects.select_for_update(skip_locked=True)
                    .filter(due, sent_at__isnull=True)
                    .exclude(id__in=failed)
                    .order_by("digest_date")
                    .first()
                )
                if digest is None:
                    return sent
                digest.sent_at = now
                digest.save(update_fields=["sent_at"])
                if _send_digest(digest):
                    sent += 1
        except Exception:
            if digest is None:
                raise
            # The claim rolls back, so the next run tries this digest again.
            capture_exception()
            logger.exception("messaging_failure_digest_send_failed", digest_id=str(digest.id))
            failed.add(str(digest.id))


def _send_digest(digest: MessagingFailureDigest) -> bool:
    user = User.objects.filter(id=digest.user_id, is_active=True).first()
    if user is None:
        return False
    entries = list(
        MessagingFailureDigestEntry.objects.unscoped()
        .filter(digest=digest)
        .select_related("episode")
        .order_by("created_at")
    )
    teams = Team.objects.select_related("organization").in_bulk({entry.team_id for entry in entries})
    wanted = still_wanted(user, teams.values(), {entry.episode.resource_id for entry in entries})
    kept = [entry for entry in entries if (entry.team_id, entry.episode.resource_id) in wanted]
    if not kept:
        return False
    items = [_item(entry, teams[entry.team_id]) for entry in kept]
    message = EmailMessage(
        campaign_key=f"{TEMPLATE_NAME}_{user.id}_{digest.digest_date.isoformat()}",
        template_name=TEMPLATE_NAME,
        # SMTP refuses a subject with a line break, which a saved workflow name can hold.
        subject=single_line(items[0]["title"] if len(items) == 1 else f"{items[0]['title']} and {len(items) - 1} more"),
        template_context={"entries": items},
        track_clicks=True,
    )
    message.add_user_recipient(user)
    message.send()
    return True


def _item(entry: MessagingFailureDigestEntry, team: Team) -> dict[str, str]:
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
        "project": defanged(team.name),
        "fix_url": f"{entry.fix_url}{separator}{tags}",
    }
