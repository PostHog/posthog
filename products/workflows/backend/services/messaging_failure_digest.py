"""Sends each person's daily email of the messaging failures they were notified about."""

from datetime import UTC, datetime, time, timedelta
from urllib.parse import urlencode

from django.core.cache import caches
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

import structlog

from posthog.email import EmailMessage, WorkflowsEmailError, is_email_available, single_line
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
# As long as Workflows keeps an idempotency key, so a retry after a lost response sends the same batch under the same key.
BATCH_HELD_FOR = timedelta(days=7)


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
        batch_key = f"{TEMPLATE_NAME}_batch_{user_id}"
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
                # Workflows may have queued an earlier attempt whose response was lost. Sending that batch again keeps
                # its campaign key, so Workflows replays it instead of sending its failures a second time.
                held = set(caches["messaging_failure_digest"].get(batch_key) or ())
                digests = [digest for digest in digests if str(digest.id) in held] or digests
                caches["messaging_failure_digest"].set(
                    batch_key, [str(digest.id) for digest in digests], timeout=int(BATCH_HELD_FOR.total_seconds())
                )
                # Claimed before the send, so the only write after the provider takes the email is the commit.
                MessagingFailureDigest.objects.filter(user_id=user_id, id__in=[digest.id for digest in digests]).update(
                    sent_at=claimed_at
                )
                if _send_digest(user_id, digests):
                    sent += 1
            caches["messaging_failure_digest"].delete(batch_key)
        except Exception:
            # The claim rolls back, so the next run tries these digests again. A retry reuses the campaign key, whose
            # idempotency key stops Workflows from sending an email it already took.
            capture_exception()
            logger.exception("messaging_failure_digest_send_failed", user_id=user_id)
    return sent


def _send_digest(user_id: int, digests: list[MessagingFailureDigest]) -> bool:
    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None:
        return False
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
        return False
    items = [_item(entry, project_name) for entry, project_name in kept]
    message = EmailMessage(
        campaign_key=f"{TEMPLATE_NAME}_{user.id}_{digests[-1].digest_date.isoformat()}",
        template_name=TEMPLATE_NAME,
        # SMTP refuses a subject with a line break, which a saved workflow name can hold.
        subject=single_line(items[0]["title"] if len(items) == 1 else f"{items[0]['title']} and {len(items) - 1} more"),
        template_context={"entries": items},
        track_clicks=True,
    )
    message.add_user_recipient(user)
    # Sent inside the claim's transaction, so a transport error rolls the claim back. The provider refuses an
    # address only for good, such as after a hard bounce, so a refused email keeps its claim and is not retried.
    try:
        refused = message.send(send_async=False, retry=False)
    except WorkflowsEmailError as err:
        if not _is_permanent(err):
            raise
        # Sending the same email again would fail again, and the hourly retries would hold back every later digest.
        capture_exception(err)
        logger.warning("messaging_failure_digest_rejected", user_id=user_id, code=err.code, status_code=err.status_code)
        return False
    return not refused


# Refusals Workflows answers with a 400 although they lift once someone fixes the sending project's settings.
SETTINGS_REFUSALS = frozenset({"transactional_email_paused", "sender_not_verified", "sender_unavailable"})


def _is_permanent(err: WorkflowsEmailError) -> bool:
    # Only a malformed or oversized request fails the same way again. Other refusals, such as paused sending or the
    # quota, can lift before the next run.
    return err.status_code in (400, 413) and err.code not in SETTINGS_REFUSALS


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
