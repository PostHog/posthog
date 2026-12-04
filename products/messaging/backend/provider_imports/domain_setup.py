"""Domain steps every provider import with sending domains shares: listing a tool's domains, and adding the ones it
verified to PostHog."""

from collections import Counter
from collections.abc import Iterable

from django.conf import settings
from django.db import connection, transaction

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from rest_framework.exceptions import ValidationError

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord
from posthog.models import Team, User
from posthog.models.integration.email import (
    MAX_UNVERIFIED_EMAIL_DOMAINS_PER_ORGANIZATION,
    EmailIntegration,
    UnverifiedEmailDomainLimitReached,
    disposable_email_domains_list,
    free_email_domains_list,
    lock_sender_domain,
    organization_email_domains,
)
from posthog.rate_limit import EmailSenderCreateThrottle

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import CheckRequest, Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.messaging.backend.provider_imports.base import (
    DomainSetupCheck,
    ImportAccessLost,
    ImportContext,
    ImportItem,
    SavedPage,
)

logger = structlog.get_logger(__name__)

DOMAIN_SETUP_STEP = "domain_setup"
EMAIL_SENDERS_PER_HOUR = EmailSenderCreateThrottle().num_requests
# The label PostHog uses for a sender's MAIL FROM subdomain unless the person picks another.
MAIL_FROM_DEFAULT = "feedback"
# Tried in order when the tool already has a record on the default label.
MAIL_FROM_ALTERNATIVES = ("bounce", "posthog-bounce", "ph-feedback")
# The address the add-domain flow suggests. A sender sends from any address on its domain.
SENDER_LOCAL_PART = "hello"


@frozen
class SourceDomain:
    """A sending domain as another tool has it."""

    # Lowercased.
    name: str
    verified: bool
    # The first label of each DNS record the tool asks for on this domain, lowercased, such as `feedback` for
    # `feedback.example.com`.
    record_labels: frozenset[str] = frozenset()
    mx_labels: frozenset[str] = frozenset()


def check_domain_setup(team_id: int, organization_id: str, names: Iterable[str], checked_all: bool) -> DomainSetupCheck:
    """Which of the tool's verified domains, named by `names`, the domain setup step would add."""
    team_domains = set(senders_by_domain(team_id))
    candidates = [
        name
        for name in dict.fromkeys(names)
        if name
        and name not in team_domains
        and name not in free_email_domains_list
        and name not in disposable_email_domains_list
    ]
    organization_domains = organization_email_domains(organization_id)
    slots_left = organization_domains.unverified_slots_left
    fits: list[str] = []
    wont_fit: list[str] = []
    for name in candidates:
        if not organization_domains.takes_unverified_slot(name):
            fits.append(name)
        elif slots_left > 0:
            slots_left -= 1
            fits.append(name)
        else:
            wont_fit.append(name)
    return DomainSetupCheck(
        fits=tuple(fits),
        wont_fit=tuple(wont_fit),
        unverified_slots_left=organization_domains.unverified_slots_left,
        unverified_limit=MAX_UNVERIFIED_EMAIL_DOMAINS_PER_ORGANIZATION,
        checked_all=checked_all,
    )


def senders_by_domain(team_id: int) -> dict[str, list[IntegrationRecord]]:
    by_domain: dict[str, list[IntegrationRecord]] = {}
    for sender in IntegrationManager.email.credentials.list(team_id):
        by_domain.setdefault(str(sender.config.get("domain", "")).lower(), []).append(sender)
    return by_domain


def sender_url(senders: list[IntegrationRecord]) -> str:
    return f"/workflows/channels/email/{senders[0].id}" if senders else "/workflows/channels"


def save_domain_list(context: ImportContext, domains: list[SourceDomain], tool: str) -> SavedPage:
    """Lists the tool's domains and which of them can already send from PostHog."""
    by_domain = senders_by_domain(context.team_id)
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for domain in domains:
        senders = by_domain.get(domain.name, [])
        ready = any(sender.config.get("verified") for sender in senders)
        notes: list[str] = []
        if not ready:
            notes.append(
                "Waiting for DNS. Check the records on this domain's page."
                if senders
                else "Add this domain in PostHog to get its DNS records."
            )
        if MAIL_FROM_DEFAULT in domain.mx_labels:
            notes.append(
                f"{tool} already uses the {MAIL_FROM_DEFAULT} subdomain here. Choose a different MAIL FROM subdomain "
                "in PostHog, or both tools will share one MX record and one of them will break."
            )
        counts["ready" if ready else "needs_setup"] += 1
        items.append(ImportItem(label=domain.name, status="listed", url=sender_url(senders), notes=tuple(notes)))
    return SavedPage(imported=0, counts=dict(counts), items=tuple(items))


def save_domain_setup(context: ImportContext, domains: list[SourceDomain], tool: str) -> SavedPage:
    """Add each domain the tool verified through the same path as adding one by hand, so its limits and checks apply.

    Template steps run after this step, so they find the new sender by the domain they send from.
    """
    # The page keeps the organization lock from its first sender, so taking a later domain's lock after it could
    # deadlock with someone adding that domain by hand, who takes the domain lock first.
    with connection.cursor() as cursor:
        for name in sorted({domain.name for domain in domains} - {""}):
            lock_sender_domain(cursor, name)
    by_domain = senders_by_domain(context.team_id)
    team = (
        Team.objects.select_related("organization")
        .only("organization__id", "organization__name")
        .get(id=context.team_id)
    )
    created_by = User.objects.filter(id=context.created_by_id).first() if context.created_by_id else None
    # Starting the step needed project admin and integration edit access, and the run checks only workflow access.
    subject = Subject(user_id=created_by.pk) if created_by else None
    if subject is None or not all(
        authorization.check(
            [
                CheckRequest(resource=Resource.project(context.team_id), action=Action.EDIT, subject=subject),
                CheckRequest(
                    resource=Resource(type=ResourceType.INTEGRATION, project_id=context.team_id),
                    action=Action.EDIT,
                    subject=subject,
                ),
            ]
        )
    ):
        raise ImportAccessLost(
            "The person who started this import can't add sending domains in this project anymore, so it stopped."
        )
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for domain in domains:
        name = domain.name
        if not name:
            continue
        senders = by_domain.get(name, [])
        if senders:
            ready = any(sender.config.get("verified") for sender in senders)
            counts["ready" if ready else "pending"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="skipped",
                    url=sender_url(senders),
                    notes=() if ready else ("Already in PostHog. Publish its DNS records so PostHog can verify it.",),
                )
            )
            continue
        if not domain.verified:
            counts["not_verified"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="listed",
                    url=sender_url([]),
                    notes=(
                        f"{tool} hasn't verified this domain, so it wasn't added. Add it yourself if you send from it.",
                    ),
                )
            )
            continue
        if not EmailSenderCreateThrottle().allow_for_organization(str(team.organization_id)):
            counts["rate_limited"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="listed",
                    url=sender_url([]),
                    notes=(
                        f"PostHog adds up to {EMAIL_SENDERS_PER_HOUR} sending domains an hour for each organization. "
                        "Import again later to add this one.",
                    ),
                )
            )
            continue
        mail_from = _free_mail_from_label(domain)
        try:
            # One domain's failure must not roll back the senders, and SES identities, added before it on this page.
            with transaction.atomic():
                sender = EmailIntegration.create_native_integration(
                    {
                        "email": f"{SENDER_LOCAL_PART}@{name}",
                        "name": team.organization.name,
                        # A local stack has no SES, so it adds domains on Maildev like the add-domain flow does there.
                        "provider": "maildev" if settings.DEBUG else "ses",
                        "mail_from_subdomain": mail_from,
                    },
                    team_id=context.team_id,
                    organization_id=str(team.organization_id),
                    created_by=created_by,
                )
        except UnverifiedEmailDomainLimitReached:
            counts["over_limit"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="listed",
                    url=sender_url([]),
                    notes=(
                        f"Your organization can have {MAX_UNVERIFIED_EMAIL_DOMAINS_PER_ORGANIZATION} domains waiting "
                        "for verification. Add this one once one of them verifies.",
                    ),
                )
            )
            continue
        except ValidationError as e:
            counts["failed"] += 1
            items.append(ImportItem(label=name, status="failed", url=sender_url([]), notes=(_error_text(e),)))
            continue
        except (ClientError, BotoCoreError):
            logger.exception("provider_import_domain_setup_failed", team_id=context.team_id, domain=name, tool=tool)
            counts["failed"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="failed",
                    url=sender_url([]),
                    notes=("PostHog couldn't add this domain. Import again later, or add it under Channels.",),
                )
            )
            continue
        by_domain[name] = [sender]
        notes = ["Publish the DNS records below so PostHog can verify this domain."]
        # Another project in the organization may already have the domain, and then its label wins.
        mail_from = str(sender.config.get("mail_from_subdomain") or mail_from)
        if mail_from != MAIL_FROM_DEFAULT and MAIL_FROM_DEFAULT in domain.mx_labels:
            notes.append(
                f"{tool} already uses the {MAIL_FROM_DEFAULT} subdomain here, so PostHog uses {mail_from} for "
                "bounces instead."
            )
        counts["created"] += 1
        items.append(ImportItem(label=name, status="created", url=sender_url([sender]), notes=tuple(notes)))
    return SavedPage(imported=counts["created"], counts=dict(counts), items=tuple(items))


def _free_mail_from_label(domain: SourceDomain) -> str:
    return next(
        (label for label in (MAIL_FROM_DEFAULT, *MAIL_FROM_ALTERNATIVES) if label not in domain.record_labels),
        MAIL_FROM_ALTERNATIVES[-1],
    )


def _error_text(error: ValidationError) -> str:
    detail = error.detail
    if isinstance(detail, dict):
        return " ".join(
            " ".join(map(str, messages)) if isinstance(messages, list) else str(messages)
            for messages in detail.values()
        )
    else:
        return " ".join(map(str, detail))
