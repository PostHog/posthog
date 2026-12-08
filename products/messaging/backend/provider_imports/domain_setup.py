"""Adds the sending domains a provider verified to PostHog, for every importer with an Add sending domains step.

Each provider reads its own domains and hands them over as `ProviderDomain`s. Adding one goes through the same path as
adding a domain by hand, so its limits and checks apply.
"""

from collections import Counter
from collections.abc import Iterable
from time import sleep
from typing import Any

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
    EmailProviderBusy,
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
    ImportItemStatus,
    ImportStepSpec,
    SavedPage,
)

logger = structlog.get_logger(__name__)

DOMAIN_SETUP_STEP = "domain_setup"
# A provider can ask for a wait between pages, so the domain check stops reading once this much time has passed.
DOMAIN_CHECK_BUDGET_SECONDS = 15
EMAIL_SENDERS_PER_HOUR = EmailSenderCreateThrottle().num_requests
# The label PostHog uses for a sender's MAIL FROM subdomain unless the person picks another.
MAIL_FROM_DEFAULT = "feedback"
# Tried in order when the provider already has a record on the default label.
MAIL_FROM_ALTERNATIVES = ("bounce", "posthog-bounce", "ph-feedback")
# The address the add-domain flow suggests. A sender sends from any address on its domain.
SENDER_LOCAL_PART = "hello"


@frozen
class ProviderDomain:
    name: str
    verified: bool
    # The label right under the domain of each DNS record the provider has there, such as "send" for send.example.com.
    record_labels: frozenset[str] = frozenset()
    # Notes the provider adds to the domain's line in the summary.
    notes: tuple[str, ...] = ()
    # Why an unverified domain was left out, when the provider knows better than "not verified".
    left_out_note: str = ""


def domain_setup_step(provider_label: str, uses: str, extra_counts: tuple[tuple[str, str], ...] = ()) -> ImportStepSpec:
    return ImportStepSpec(
        key=DOMAIN_SETUP_STEP,
        label="Add sending domains",
        description=(
            f"Adds each domain {provider_label} verified to PostHog, so you get the DNS records to publish. {uses}"
        ),
        count_labels=(
            ("created", "Added to PostHog"),
            ("ready", "Already in PostHog and ready to send"),
            ("pending", "Already in PostHog, waiting for DNS records"),
            ("not_verified", f"Not verified in {provider_label}, left out"),
            ("over_limit", "Add later, once a domain verifies"),
            ("rate_limited", "Add later, the hourly limit was reached"),
            ("failed", "Couldn't be added"),
            *extra_counts,
        ),
        opt_in=True,
        replaces="domains",
    )


def record_label(record_name: str, domain: str) -> str:
    """The label right under `domain` of a record name given either relative to the domain or in full."""
    name = record_name.strip().rstrip(".").lower()
    domain = domain.lower()
    if name == domain:
        return ""
    if name.endswith(f".{domain}"):
        name = name[: -len(domain) - 1]
    return name.rsplit(".", 1)[-1]


def senders_by_domain(team_id: int) -> dict[str, list[IntegrationRecord]]:
    senders: dict[str, list[IntegrationRecord]] = {}
    for sender in IntegrationManager.email.credentials.list(team_id):
        senders.setdefault(str(sender.config.get("domain", "")).lower(), []).append(sender)
    return senders


def sender_url(senders: list[IntegrationRecord]) -> str:
    return f"/workflows/channels/email/{senders[0].id}" if senders else "/workflows/channels"


def can_add(name: str, team_domains: Iterable[str]) -> bool:
    return (
        bool(name)
        and name not in team_domains
        and name not in free_email_domains_list
        and name not in disposable_email_domains_list
    )


def plan_domain_setup(organization_id: str, names: Iterable[str], checked_all: bool = True) -> DomainSetupCheck:
    """Split the verified domains not yet in the project into those the organization's limit lets in and the rest."""
    organization_domains = organization_email_domains(organization_id)
    slots_left = organization_domains.unverified_slots_left
    fits: list[str] = []
    wont_fit: list[str] = []
    for name in dict.fromkeys(names):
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


# SES verifies one domain a second for every project together, so a page waits its turn for each domain.
PROVIDER_BUSY_ATTEMPTS = 5


def _add_sender_when_provider_is_free(config: dict, **kwargs: Any) -> IntegrationRecord:
    for attempt in range(PROVIDER_BUSY_ATTEMPTS):
        try:
            # One domain's failure must not roll back the senders, and SES identities, added before it on this page.
            with transaction.atomic():
                return EmailIntegration.create_native_integration(config, **kwargs)
        except EmailProviderBusy as busy:
            if attempt == PROVIDER_BUSY_ATTEMPTS - 1:
                raise
            sleep(busy.retry_after)
    raise AssertionError("unreachable")


def save_domain_setup(context: ImportContext, domains: list[ProviderDomain], provider_label: str) -> SavedPage:
    """Add each verified domain. Templates and automations run after this step, so they find the new sender by the
    domain they send from."""
    # The page keeps the organization lock from its first sender, so taking a later domain's lock after it could
    # deadlock with someone adding that domain by hand, who takes the domain lock first.
    with connection.cursor() as cursor:
        for name in sorted({domain.name.strip().lower() for domain in domains} - {""}):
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

    def listed(domain: ProviderDomain, count: str, note: str, status: ImportItemStatus = "listed") -> None:
        counts[count] += 1
        items.append(
            ImportItem(
                label=domain.name.strip().lower(), status=status, url=sender_url([]), notes=(note, *domain.notes)
            )
        )

    for domain in domains:
        name = domain.name.strip().lower()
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
                    notes=(
                        *(() if ready else ("Already in PostHog. Publish its DNS records so PostHog can verify it.",)),
                        *domain.notes,
                    ),
                )
            )
            continue
        if not domain.verified:
            listed(
                domain,
                "not_verified",
                domain.left_out_note
                or f"{provider_label} hasn't verified this domain, so it wasn't added. Add it yourself if you send from it.",
            )
            continue
        if not EmailSenderCreateThrottle().allow_for_organization(str(team.organization_id)):
            listed(
                domain,
                "rate_limited",
                f"PostHog adds up to {EMAIL_SENDERS_PER_HOUR} sending domains an hour for each organization. "
                "Import again later to add this one.",
            )
            continue
        mail_from = free_mail_from_label(domain.record_labels)
        try:
            sender = _add_sender_when_provider_is_free(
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
        except EmailProviderBusy:
            listed(
                domain,
                "failed",
                "The email provider was busy checking other domains. Import again later to add this one.",
                status="failed",
            )
            continue
        except UnverifiedEmailDomainLimitReached:
            listed(
                domain,
                "over_limit",
                f"Your organization can have {MAX_UNVERIFIED_EMAIL_DOMAINS_PER_ORGANIZATION} domains waiting "
                "for verification. Add this one once one of them verifies.",
            )
            continue
        except ValidationError as e:
            listed(domain, "failed", _error_text(e), status="failed")
            continue
        except (ClientError, BotoCoreError):
            logger.exception(
                "provider_import_domain_setup_failed", provider=provider_label, team_id=context.team_id, domain=name
            )
            listed(
                domain,
                "failed",
                "PostHog couldn't add this domain. Import again later, or add it under Channels.",
                status="failed",
            )
            continue
        by_domain[name] = [sender]
        notes = ["Publish the DNS records below so PostHog can verify this domain."]
        # Another project in the organization may already have the domain, and then its label wins.
        mail_from = str(sender.config.get("mail_from_subdomain") or mail_from)
        if mail_from != MAIL_FROM_DEFAULT and MAIL_FROM_DEFAULT in domain.record_labels:
            notes.append(
                f"{provider_label} already uses the {MAIL_FROM_DEFAULT} subdomain here, so PostHog uses {mail_from} "
                "for bounces instead."
            )
        counts["created"] += 1
        items.append(ImportItem(label=name, status="created", url=sender_url([sender]), notes=(*notes, *domain.notes)))
    return SavedPage(imported=counts["created"], counts=dict(counts), items=tuple(items))


def free_mail_from_label(taken: frozenset[str]) -> str:
    return next(
        (label for label in (MAIL_FROM_DEFAULT, *MAIL_FROM_ALTERNATIVES) if label not in taken),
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
