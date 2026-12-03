"""Imports suppressions, topics and unsubscribes from Resend.

Resend has no read-only key, so the customer hands over one that can do anything in their account. The run keeps it
only until it ends, and a new import asks for it again. Contacts become people only in the contacts step, matched by
email; the other contact steps read only who opted out.
"""

import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from email.utils import parseaddr
from functools import partial
from typing import Any
from urllib.parse import quote

from django.conf import settings
from django.db import connection, transaction
from django.utils.dateparse import parse_datetime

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
from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
    PreferenceStatus,
)
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ImportProviderKey
from products.messaging.backend.provider_imports.base import (
    DomainSetupCheck,
    ImportAccessLost,
    ImportContext,
    ImportCredentials,
    ImportCredentialsInvalid,
    ImportCredentialsMissing,
    ImportItem,
    ImportPage,
    ImportProvider,
    ImportProviderUnavailable,
    ImportStepSpec,
    ImportTooLarge,
    SavedPage,
    StepCheckpoint,
    UnknownImportStep,
)
from products.messaging.backend.provider_imports.contacts import (
    CONTACT_COUNT_LABELS,
    ContactCollector,
    ContactList,
    new_people_page,
    new_people_step,
    save_contact_lists,
    save_contact_properties,
)
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.provider_imports.images import TemplateImages
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.provider_imports.resend_templates import (
    ConvertedTemplate,
    convert_template,
    convert_text,
)
from products.messaging.backend.provider_imports.senders import sender_for_address
from products.messaging.backend.services.imported_data import (
    ImportedCategory,
    ImportedSuppression,
    code_email_keys,
    import_categories,
    import_opt_outs,
    import_suppressions,
    taken_template_keys,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design
from products.messaging.backend.services.resend_client import (
    ResendAPIError,
    ResendClient,
    ResendClientStopped,
    ResendKeyCannotRead,
    ResendKeyRejected,
    ResendPage,
    ResendRateLimited,
    read_ahead,
)
from products.workflows.backend.facade.contracts import EmailImageSource, ImportedEmail, ImportedStepEmail
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH, resend_segment_description
from products.workflows.backend.facade.workflow_imports import (
    import_resend_automation,
    imported_resend_automation_ids,
    reuse_import_access,
)
from products.workflows.backend.facade.writes import defer_hog_flow_reloads

logger = structlog.get_logger(__name__)

# The key check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit or retry.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
# Resend can ask for a wait between pages, so the domain check stops reading once this much time has passed.
DOMAIN_CHECK_BUDGET_SECONDS = 15
EMAIL_SENDERS_PER_HOUR = EmailSenderCreateThrottle().num_requests
MISSING_KEY_MESSAGE = "Enter your Resend API key. PostHog doesn't keep it between imports."
EXPIRED_KEY_MESSAGE = "PostHog deleted the Resend API key when this import ended. Start a new import."
INVALID_KEY_MESSAGE = (
    "Resend rejected this API key. Check that you copied all of it and that it's still active on your Resend "
    "API keys page."
)
SENDING_ONLY_KEY_MESSAGE = (
    "This Resend API key can only send email, so it can't read your data. Create a key with full access and try again."
)
RATE_LIMITED_MESSAGE = "Resend kept asking PostHog to slow down. Import again later."
# Each segment becomes its own cohort, and the contacts step saves them all in one transaction.
MAX_SEGMENTS = 500
TOO_MANY_SEGMENTS_MESSAGE = (
    f"This account has more than {MAX_SEGMENTS} segments, more than one import takes. Upload the segments you need "
    "as CSV files instead."
)
TOPIC_KEY_PREFIX = "resend_"
# Sending by key caps it at 256 characters, the longest tag value SES takes.
TEMPLATE_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
IMPORT_TAG = "imported-from-resend"
# The label PostHog uses for a sender's MAIL FROM subdomain unless the person picks another.
MAIL_FROM_DEFAULT = "feedback"
# Tried in order when Resend already has a record on the default label.
MAIL_FROM_ALTERNATIVES = ("bounce", "posthog-bounce", "ph-feedback")
# The address the add-domain flow suggests. A sender sends from any address on its domain.
SENDER_LOCAL_PART = "hello"
DOMAIN_SETUP_STEP = "domain_setup"

_SUPPRESSION_ORIGINS: dict[str, tuple[SuppressionSource, str]] = {
    "bounce": (SuppressionSource.BOUNCE, "Imported from Resend (bounced)"),
    "complaint": (SuppressionSource.COMPLAINT, "Imported from Resend (spam complaint)"),
    "manual": (SuppressionSource.MANUAL, "Imported from Resend (added by your team)"),
}


class ResendImportProvider(ImportProvider):
    key = ImportProviderKey.RESEND.value
    label = ImportProviderKey.RESEND.label
    retains_credentials = False
    resumes_after_failure = True
    feature_flag = "workflows-resend-import"
    image_source = EmailImageSource(
        key="resend",
        label="Resend",
        hosts=("resend-attachments.s3.amazonaws.com", "resend-attachments.s3.us-east-1.amazonaws.com"),
    )
    api_key_label = "Resend API key"
    api_key_help = (
        "Resend has no read-only keys, so this needs a key with full access. PostHog only reads from your account, "
        "deletes the key as soon as the import ends, and asks for it again next time. Delete the key in Resend "
        "afterward if you'd like."
    )
    api_key_url = "https://resend.com/api-keys"
    not_imported = "API keys, webhooks, send history and stats stay in Resend, so rebuild what you need."
    next_steps = (
        "Add each sending domain in PostHog, unless the import added it, and publish its DNS records. PostHog signs "
        "mail with its own keys, so this needs new records. Leave your Resend records in place, because both tools can sign mail for one domain "
        "while you move.",
        "Open each template with notes and fix what they mention, then send yourself a test.",
        "Make a template transactional and change your app to send it through PostHog. Start with a low-risk email "
        "and move the rest one at a time.",
        "If you send a lot of email, move it over several days. Mailbox providers slow down mail from a sender "
        "whose volume jumps.",
        "Once nothing sends through Resend, remove its DNS records and delete the API key you created for this import.",
    )
    steps = (
        ImportStepSpec(
            key="topics",
            label="Topics",
            description="Creates a marketing message category for each Resend topic.",
            count_labels=(
                ("created", "New categories"),
                ("matched", "Matched an existing category"),
                ("already_present", "Already in PostHog, left as they are"),
                ("private", "Private topics, left in Resend"),
            ),
        ),
        ImportStepSpec(
            key="suppressions",
            label="Suppression list",
            description="Adds every address on your Resend suppression list to your PostHog suppression list.",
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("complained", "Spam complaints, which block marketing email only. Resend blocks all email to them."),
                ("manual", "Added by your team, which block marketing email only. Resend blocks all email to them."),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
            ),
        ),
        ImportStepSpec(
            key="opt_outs",
            label="Unsubscribed contacts",
            description=(
                "Opts contacts who unsubscribed in Resend out of all marketing email, by email address. This works "
                "whether or not you import the contacts as people."
            ),
            count_labels=(
                ("opted_out", "Newly opted out"),
                ("already_present", "Already in PostHog, left as they are"),
                ("subscribed", "Still subscribed, not imported"),
            ),
        ),
        ImportStepSpec(
            key=DOMAIN_SETUP_STEP,
            label="Add sending domains",
            description=(
                "Adds each domain Resend verified to PostHog, so you get the DNS records to publish. Templates and "
                "draft workflows from this import use it, and can send once PostHog verifies it."
            ),
            count_labels=(
                ("created", "Added to PostHog"),
                ("ready", "Already in PostHog and ready to send"),
                ("pending", "Already in PostHog, waiting for DNS records"),
                ("not_verified", "Not verified in Resend, left out"),
                ("over_limit", "Add later, once a domain verifies"),
                ("rate_limited", "Add later, the hourly limit was reached"),
                ("failed", "Couldn't be added"),
            ),
            opt_in=True,
            replaces="domains",
        ),
        ImportStepSpec(
            key="templates",
            label="Templates",
            description=(
                "Copies each template into your PostHog library with its alias as the key, and notes anything to "
                "review. Templates you already have here stay as they are."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
            ),
        ),
        ImportStepSpec(
            key="automations",
            label="Automations",
            description=(
                "Creates a draft workflow from each Resend automation, with notes on what to set before you enable "
                "it. Drafts never send on their own."
            ),
            count_labels=(
                ("created", "New draft workflows"),
                ("already_present", "Imported before, left as they are"),
                ("failed", "Couldn't be imported"),
            ),
        ),
        ImportStepSpec(
            key="domains",
            label="Sending domains",
            description=(
                "Lists your Resend domains and which of them can already send from PostHog. Domains can't be copied, "
                "because PostHog signs mail with its own keys, so each one needs new DNS records."
            ),
            count_labels=(("ready", "Ready to send from PostHog"), ("needs_setup", "Need new DNS records")),
        ),
        ImportStepSpec(
            key="topic_opt_outs",
            label="Topic preferences",
            description=(
                "Opts contacts out of each topic they left in Resend. Resend only shares this one contact at a "
                "time, so PostHog reads up to about 25,000 contacts an hour."
            ),
            count_labels=(("opted_out", "People with a new topic opt-out"), ("contacts", "Contacts checked")),
            total_from=("opt_outs",),
        ),
        # Needs the opt-out steps in the same run and after them, so no imported contact can be sent marketing email
        # they left in Resend.
        ImportStepSpec(
            key="contacts",
            label="Contacts",
            description=(
                "Matches each contact to a person in PostHog by email and fills in their first and last name where "
                "PostHog has none. Fills a cohort with all your contacts and one with each segment's contacts. "
                "Needs Suppression list, Unsubscribed contacts and Topic "
                "preferences selected too, so no one who left in Resend gets marketing email."
            ),
            count_labels=CONTACT_COUNT_LABELS,
            requires=("suppressions", "opt_outs", "topic_opt_outs"),
            needs=("suppressions", "opt_outs", "topic_opt_outs"),
            counts_as_events=True,
        ),
        new_people_step("Resend"),
        # Last, because its slow scan can outlast the run, and the next import picks it up where it stopped.
        ImportStepSpec(
            key="contact_properties",
            label="Contact properties",
            description=(
                "Copies each contact's custom properties, such as a plan or company, to their person where PostHog "
                "has no value yet. Needs Contacts selected too. Resend only shares these one contact at a time, so "
                "PostHog reads up to about 25,000 contacts an hour."
            ),
            count_labels=(("people", "People with properties sent"), ("contacts", "Contacts checked")),
            total_from=("contacts", "opt_outs"),
            requires=("contacts",),
            needs=("contacts",),
            counts_as_events=True,
        ),
    )

    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
        if not api_key.isascii():
            raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE)
        client = ResendClient(
            api_key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0, max_transient_retries=0
        )
        with _translated_errors():
            client.check_access()
        return ImportCredentials(api_key=api_key)

    def check_domain_setup(self, team_id: int, organization_id: str, api_key: str | None) -> DomainSetupCheck:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
        if not api_key.isascii():
            raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE)
        client = ResendClient(
            api_key,
            timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS,
            max_rate_limit_waits=0,
            max_transient_retries=0,
        )
        team_domains = set(_senders_by_domain(team_id))
        names: list[str] = []
        checked_all = True
        deadline = threading.Timer(DOMAIN_CHECK_BUDGET_SECONDS, client.stop)
        deadline.start()
        try:
            with _translated_errors():
                for page in client.pages("/domains"):
                    names.extend(
                        name
                        for domain in page.data
                        if (name := str(domain.get("name") or "").strip().lower())
                        and domain.get("status") == "verified"
                        and name not in team_domains
                        and name not in free_email_domains_list
                        and name not in disposable_email_domains_list
                    )
        except ResendClientStopped:
            checked_all = False
        finally:
            deadline.cancel()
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

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_KEY_MESSAGE)
        client = ResendClient(context.api_key)
        with _translated_errors():
            match step:
                case "topics":
                    yield from _fetch_topics(client, context, checkpoint)
                case "suppressions":
                    yield from _fetch_suppressions(client, context, checkpoint)
                case "contacts":
                    yield from _fetch_contacts(client, context)
                case "new_people":
                    yield ImportPage(processed=0, save=new_people_page)
                case "contact_properties":
                    yield from _fetch_contact_properties(client, context, checkpoint)
                case "opt_outs":
                    yield from _fetch_opt_outs(client, context, checkpoint)
                case "topic_opt_outs":
                    yield from _fetch_topic_opt_outs(client, context, checkpoint)
                case "templates":
                    yield from _fetch_templates(client, context, checkpoint)
                case "automations":
                    yield from _fetch_automations(client, context, checkpoint)
                case "domains":
                    yield from _fetch_domains(client, context, checkpoint, _save_domains)
                case "domain_setup":
                    yield from _fetch_domains(client, context, checkpoint, _save_domain_setup)
                case _:
                    raise UnknownImportStep(f"Resend has no import step named {step}.")


@contextmanager
def _translated_errors() -> Iterator[None]:
    try:
        yield
    except ResendKeyCannotRead as e:
        raise ImportCredentialsInvalid(SENDING_ONLY_KEY_MESSAGE) from e
    except ResendKeyRejected as e:
        raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE) from e
    except ResendRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except ResendAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


def _after(checkpoint: StepCheckpoint | None) -> str | None:
    value = checkpoint.get("after") if checkpoint else None
    return str(value) if value else None


def _next_checkpoint(next_after: str | None) -> StepCheckpoint | None:
    return {"after": next_after} if next_after else None


def _topic_key(topic_id: str) -> str:
    return f"{TOPIC_KEY_PREFIX}{topic_id}"[:64]


def _to_category(topic: dict[str, Any]) -> ImportedCategory | None:
    topic_id = topic.get("id")
    if not topic_id:
        return None
    return ImportedCategory(
        key=_topic_key(str(topic_id)),
        name=str(topic.get("name") or topic_id)[:128],
        description=str(topic.get("description") or ""),
    )


def _fetch_topics(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.pages("/topics", _after(checkpoint)):
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_topics, context, page.data),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_topics(context: ImportContext, topics: list[dict[str, Any]]) -> SavedPage:
    # The PostHog preferences page lists every category, so a private topic would show to every recipient.
    private = [topic for topic in topics if topic.get("visibility") == "private"]
    public = [topic for topic in topics if topic.get("visibility") != "private"]
    categories = [category for category in map(_to_category, public) if category]
    result = import_categories(context.team_id, categories, context.created_by_id, context.category_matches)
    return SavedPage(
        imported=result.created,
        category_matches=result.matches,
        counts={
            "created": result.created,
            "matched": result.matched,
            "already_present": result.already_present,
            "private": len(private),
        },
        warnings=tuple(
            warning
            for warning in (
                _named(
                    "Resend sends these only to people who opted in",
                    [topic for topic in public if topic.get("default_subscription") == "opt_out"],
                    "Your Resend contacts keep their choice once Topic preferences finishes. Until then, and for people "
                    "you add later, PostHog sends these to everyone who hasn't opted out."
                    if "topic_opt_outs" in context.steps
                    else "PostHog sends them to everyone who hasn't opted out, so import Topic preferences too to keep "
                    "your contacts' choices.",
                ),
                _named(
                    "Private in Resend, so not imported",
                    private,
                    "PostHog shows every category on the preferences page, so create one yourself if your recipients "
                    "may see it.",
                ),
            )
            if warning
        ),
    )


def _named(lead: str, topics: list[dict[str, Any]], follow_up: str) -> str | None:
    names = [str(topic.get("name") or topic.get("id")) for topic in topics]
    return f"{lead}: {', '.join(names)}. {follow_up}" if names else None


def _fetch_suppressions(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.pages("/suppressions", _after(checkpoint)):
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_suppressions, context, page.data),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_suppressions(context: ImportContext, entries: list[dict[str, Any]]) -> SavedPage:
    imported: dict[str, ImportedSuppression] = {}
    invalid = 0
    for entry in entries:
        email = normalized_email(entry.get("email"))
        origin = _SUPPRESSION_ORIGINS.get(str(entry.get("origin")))
        if email is None or origin is None:
            invalid += 1
            continue
        source, reason = origin
        # A hard bounce outranks another entry for the same address, because only a bounce blocks transactional email.
        if email in imported and imported[email].source == SuppressionSource.BOUNCE:
            continue
        imported[email] = ImportedSuppression(
            identifier=email, source=source, reason=reason, suppressed_at=_timestamp(entry.get("created_at"))
        )
    result = import_suppressions(context.team_id, imported.values(), context.created_by_id)
    return SavedPage(
        imported=result.total_added,
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "complained": result.added.get(SuppressionSource.COMPLAINT, 0),
            "manual": result.added.get(SuppressionSource.MANUAL, 0),
            "already_present": result.already_present,
            "invalid": invalid,
        },
    )


def _timestamp(value: Any) -> datetime | None:
    try:
        return parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _fetch_contacts(client: ResendClient, context: ImportContext) -> Iterator[ImportPage]:
    # Each list's cohort fills in one go, so the step reads every contact before it saves, and a retry reads them again.
    contacts = ContactCollector()
    unsubscribed: set[str] = set()
    read = 0
    for page in client.pages("/contacts"):
        read += len(page.data)
        _collect(contacts, page.data)
        unsubscribed.update(
            email.lower()
            for contact in page.data
            if contact.get("unsubscribed") is True and (email := exact_email(contact.get("email")))
        )
    # Read before the segments, whose contacts are all repeats of contacts already read.
    repeats_merged, invalid_skipped = contacts.repeats_merged, contacts.invalid_skipped
    # The opt-out steps saw only these contacts, so a contact added to Resend later waits for the next import.
    scanned = {row["email"].lower() for row in contacts.everyone}
    segments: list[ContactList] = []
    for page in client.pages("/segments"):
        for segment in page.data:
            segment_id = str(segment.get("id") or "")
            if not segment_id:
                continue
            if len(segments) >= MAX_SEGMENTS:
                raise ImportTooLarge(TOO_MANY_SEGMENTS_MESSAGE)
            name = str(segment.get("name") or segment_id)
            members = []
            for members_page in client.pages(f"/segments/{_path_part(segment_id)}/contacts"):
                known = [
                    contact
                    for contact in members_page.data
                    if (email := exact_email(contact.get("email"))) and email.lower() in scanned
                ]
                unsubscribed.update(
                    email.lower()
                    for contact in known
                    if contact.get("unsubscribed") is True and (email := exact_email(contact.get("email")))
                )
                members += _collect(contacts, known)
            segments.append(
                ContactList(
                    cohort_name=f"{name[:MAX_SOURCE_NAME_LENGTH]} (from Resend)",
                    cohort_description=resend_segment_description(segment_id),
                    source=f'the Resend segment "{name}"',
                    rows=tuple(members),
                )
            )
    everyone = contacts.everyone
    # One shared set, so a large opt-out list isn't copied once per segment.
    non_members = frozenset(unsubscribed)
    yield ImportPage(
        processed=read,
        save=partial(
            save_contact_lists,
            context,
            replace(
                _everyone(everyone),
                non_members=non_members,
                repeats_merged=repeats_merged,
                invalid_skipped=invalid_skipped,
            ),
            # Unsubscribed contacts stay out of every cohort, as they do for the cohort of all contacts.
            [replace(segment, non_members=non_members) for segment in segments],
            contacts.other_spellings,
        ),
    )


def _property_value(value: Any) -> Any:
    # A contact's record wraps each property as {"value": ..., "type": ...}.
    return value.get("value") if isinstance(value, dict) else value


def _everyone(rows: tuple[dict[str, str], ...]) -> ContactList:
    return ContactList(
        cohort_name="Resend contacts",
        cohort_description="Imported from Resend contacts.",
        source="your Resend contacts",
        rows=rows,
    )


def _fetch_contact_properties(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    # Only a contact's own record holds its properties, so each contact costs one request, and an account that
    # defines none shouldn't read its whole contact list.
    if "contacts" not in context.steps or not any(page.data for page in client.pages("/contact-properties")):
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0))
        return
    # Saving looks up each contact's person, which can take longer than reading the next page, so the reads go on
    # meanwhile and the next save takes every page read since.
    for batch in read_ahead(
        client, client.pages("/contacts", _after(checkpoint)), partial(_read_page_properties, client)
    ):
        contacts = ContactCollector()
        for _, page_properties in batch:
            for email, properties in page_properties:
                contacts.add(email, properties)
        rows = tuple(row for row in contacts.everyone if len(row) > 1)
        read = sum(len(page.data) for page, _ in batch)
        yield ImportPage(
            processed=read,
            save=partial(save_contact_properties, context, _everyone(rows), read),
            checkpoint=_next_checkpoint(batch[-1][0].next_after),
        )


def _read_page_properties(client: ResendClient, page: ResendPage) -> list[tuple[Any, dict[str, Any]]]:
    listed = [contact for contact in page.data if contact.get("id")]
    return [
        (contact.get("email"), {name: _property_value(value) for name, value in properties.items()})
        for contact, properties in zip(listed, client.each(partial(_read_properties, client), listed))
        if properties
    ]


def _read_properties(client: ResendClient, contact: dict[str, Any]) -> dict[str, Any] | None:
    try:
        properties = client.get(f"/contacts/{_path_part(contact['id'])}").get("properties")
    except ResendAPIError as e:
        # The contact was deleted after the page listed it.
        if e.status_code == 404:
            return None
        raise
    return properties if isinstance(properties, dict) else None


def _collect(contacts: ContactCollector, page: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    rows = (
        contacts.add(
            contact.get("email"), {"first_name": contact.get("first_name"), "last_name": contact.get("last_name")}
        )
        for contact in page
    )
    return [row for row in rows if row]


def _fetch_opt_outs(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.pages("/contacts", _after(checkpoint)):
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_opt_outs, context, page.data),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_opt_outs(context: ImportContext, contacts: list[dict[str, Any]]) -> SavedPage:
    unsubscribed = {
        email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID]
        for contact in contacts
        if contact.get("unsubscribed") is True and (email := exact_email(contact.get("email")))
    }
    changed = import_opt_outs(context.team_id, unsubscribed, context.created_by_id)
    return SavedPage(
        imported=changed,
        counts={
            "opted_out": changed,
            "already_present": len(unsubscribed) - changed,
            "subscribed": len(contacts) - len(unsubscribed),
        },
    )


def _fetch_topic_opt_outs(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    topics = [topic for page in client.pages("/topics") for topic in page.data]
    # A contact's topic list doesn't say which topics are private, and the topics step leaves those out.
    private = {str(topic.get("id")) for topic in topics if topic.get("visibility") == "private"}
    # Each contact costs one request, so an account without public topics shouldn't read its whole contact list.
    if all(str(topic.get("id")) in private for topic in topics):
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0))
        return
    # A contact's topic list may leave out the name and description, so categories come from the topic itself.
    topics_by_id = {str(topic.get("id")): topic for topic in topics if topic.get("id")}
    for page in client.pages("/contacts", _after(checkpoint)):
        opted_out_of_all = _emails_opted_out_of_all(context.team_id, page.data)
        to_read = [
            (email, contact)
            for contact in page.data
            if (email := exact_email(contact.get("email"))) and contact.get("id") and email not in opted_out_of_all
        ]
        choices = client.each(partial(_read_topic_choices, client), [contact for _, contact in to_read])
        topics_by_email = {
            email: [
                topics_by_id.get(str(topic.get("id")), topic)
                for topic in contact_topics
                if topic.get("subscription") == "opt_out" and str(topic.get("id")) not in private
            ]
            for (email, _), contact_topics in zip(to_read, choices)
            if contact_topics is not None
        }
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_topic_opt_outs, context, topics_by_email, len(page.data)),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _read_topic_choices(client: ResendClient, contact: dict[str, Any]) -> list[dict[str, Any]] | None:
    try:
        return [topic for page in client.pages(f"/contacts/{_path_part(contact['id'])}/topics") for topic in page.data]
    except ResendAPIError as e:
        # The contact was deleted after the page listed it, so it has no choices left to import.
        if e.status_code == 404:
            return None
        raise


def _emails_opted_out_of_all(team_id: int, contacts: list[dict[str, Any]]) -> set[str]:
    """Who already left every topic, so their topic choices aren't worth a request. Reads what PostHog stored, because
    the step that stores it may not have run."""
    unsubscribed = [
        email
        for contact in contacts
        if contact.get("unsubscribed") is True and (email := exact_email(contact.get("email")))
    ]
    return {
        identifier
        for identifier, preferences in MessageRecipientPreference.objects.filter(
            team_id=team_id, identifier__in=unsubscribed
        ).values_list("identifier", "preferences")
        if (preferences or {}).get(ALL_MESSAGE_PREFERENCE_CATEGORY_ID) == PreferenceStatus.OPTED_OUT.value
    }


def _save_topic_opt_outs(
    context: ImportContext, topics_by_email: dict[str, list[dict[str, Any]]], contacts: int
) -> SavedPage:
    categories = {
        category.key: category
        for topics in topics_by_email.values()
        for category in map(_to_category, topics)
        if category
    }
    result = import_categories(context.team_id, categories.values(), context.created_by_id, context.category_matches)
    ids_by_key = result.ids_by_key
    opt_outs = {
        email: [ids_by_key[key] for topic in topics if (key := _topic_key(str(topic.get("id")))) in ids_by_key]
        for email, topics in topics_by_email.items()
    }
    changed = import_opt_outs(context.team_id, opt_outs, context.created_by_id)
    return SavedPage(
        imported=changed, counts={"opted_out": changed, "contacts": contacts}, category_matches=result.matches
    )


def _fetch_templates(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.pages("/templates", _after(checkpoint)):
        # The list has no content, so each template costs one more request.
        templates = [
            client.get(f"/templates/{_path_part(template['id'])}") for template in page.data if template.get("id")
        ]
        if context.images.enabled:
            taken = taken_template_keys(context.team_id, [_template_key(template) for template in templates])
            context.images.copy(_html(template) for template in templates if _template_key(template) not in taken)
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_templates, context, templates),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _template_key(template: dict[str, Any]) -> str:
    alias = str(template.get("alias") or "").strip()
    if alias and TEMPLATE_KEY_PATTERN.fullmatch(alias):
        return alias
    return f"resend-{template.get('id')}"[:256]


def _html(template: dict[str, Any]) -> str:
    return str(template.get("html") or "")


def _converted(template: dict[str, Any], images: TemplateImages) -> ConvertedTemplate:
    converted = convert_template(template)
    placed = images.place(converted.html)
    return replace(converted, html=placed.html, notes=(*converted.notes, *placed.notes))


def _save_templates(context: ImportContext, templates: list[dict[str, Any]]) -> SavedPage:
    senders = _senders(context.team_id)
    keys = [_template_key(t) for t in templates]
    code_keys = code_email_keys(context.team_id, keys)
    template_keys = set(
        MessageTemplate.objects.filter(team_id=context.team_id, key__in=keys).values_list("key", flat=True)
    )
    taken = template_keys | code_keys
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for template in templates:
        key = _template_key(template)
        name = str(template.get("name") or key)[:400]
        if key in taken:
            counts["already_present"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="skipped",
                    notes=(
                        f"Your app already sends email under the key {key}, so this template wasn't imported."
                        if key in code_keys
                        else f"A template with the key {key} is already in PostHog, or was deleted there, so it stays as it is.",
                    ),
                )
            )
            continue
        taken.add(key)
        converted = _converted(template, context.images)
        content = _email_content(template, converted, senders)
        email = content.email
        notes = (*converted.notes, *converted.send_notes, *content.subject_notes, *content.sender_notes)
        created = create_template(
            context.team_id,
            context.created_by_id,
            {
                "name": name,
                "key": key,
                "description": " ".join(("Imported from Resend.", *notes)),
                "type": "email",
                "content": {"templating": "liquid", "email": email},
                "tags": [IMPORT_TAG],
            },
        )
        counts["needs_review" if notes else "created"] += 1
        items.append(
            ImportItem(label=name, status="created", url=f"/workflows/library/templates/{created.id}", notes=notes)
        )
    return SavedPage(imported=counts["created"] + counts["needs_review"], counts=dict(counts), items=tuple(items))


def _senders(team_id: int) -> dict[str, IntegrationRecord]:
    return {
        str(sender.config.get("email", "")).lower(): sender
        for sender in IntegrationManager.email.credentials.list(team_id)
    }


@frozen
class _Sender:
    """A Resend `from` header matched to the team's PostHog senders. Resend's address and display name have `{{` and
    `{%` escaped, so they print as text in an email."""

    address: str
    name: str
    raw_address: str
    record: IntegrationRecord | None

    @property
    def verified(self) -> bool:
        return self.record is not None and bool(self.record.config.get("verified"))


def _resolve_sender(raw_from: Any, senders: Mapping[str, IntegrationRecord]) -> _Sender:
    display_name, address = parseaddr(str(raw_from or ""))
    record = sender_for_address(address, senders) if address else None
    configured_name = str(record.config.get("name") or "") if record is not None else ""
    return _Sender(
        address=literal_liquid(address),
        name=literal_liquid(display_name or configured_name),
        raw_address=address,
        record=record,
    )


@frozen
class _EmailContent:
    email: dict[str, Any]
    subject_notes: tuple[str, ...]
    sender_notes: tuple[str, ...]
    sender: _Sender


def _email_content(
    template: dict[str, Any],
    converted: ConvertedTemplate,
    senders: Mapping[str, IntegrationRecord],
    target: str = "template",
) -> _EmailContent:
    email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
    if converted.text:
        email["text"] = converted.text
    reply_to = template.get("reply_to")
    if reply_to:
        email["replyTo"] = literal_liquid(", ".join(reply_to) if isinstance(reply_to, list) else str(reply_to))
    subject_notes = (
        () if converted.subject.strip() else ("Resend has no subject for this template. Add one before you send it.",)
    )
    sender = _resolve_sender(template.get("from"), senders)
    sender_notes: tuple[str, ...] = ()
    if not sender.raw_address:
        sender_notes = ("Resend has no sender for this template. Choose one before you send it.",)
    elif sender.record is None:
        sender_notes = (f"{sender.raw_address} isn't a PostHog sender yet. Add it, then choose it on this {target}.",)
    else:
        email["from"] = {"integrationId": sender.record.id, "email": sender.address, "name": sender.name}
        if not sender.verified:
            sender_notes = (
                f"{sender.raw_address} isn't verified in PostHog yet, so this {target} can't send until it is.",
            )
    return _EmailContent(email=email, subject_notes=subject_notes, sender_notes=sender_notes, sender=sender)


def _fetch_automations(
    client: ResendClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    # Automations often share templates, and each read costs one request against the customer's rate limit.
    templates: dict[str, dict[str, Any] | None] = {}
    segments: dict[str, str | None] = {}
    for page in client.pages("/automations", _after(checkpoint)):
        automations = [client.get(f"/automations/{_path_part(item['id'])}") for item in page.data if item.get("id")]
        references = {reference for automation in automations for reference in _template_references(automation)}
        for reference in references:
            if reference not in templates:
                templates[reference] = _read_template(client, reference)
        segment_ids = {segment_id for automation in automations for segment_id in _segment_references(automation)}
        for segment_id in segment_ids:
            if segment_id not in segments:
                segments[segment_id] = _read_segment_name(client, segment_id)
        if context.images.enabled:
            imported = imported_resend_automation_ids(
                context.team_id, [str(automation.get("id")) for automation in automations]
            )
            new_references = {
                reference
                for automation in automations
                if str(automation.get("id")) not in imported
                for reference in _template_references(automation)
            }
            context.images.copy(_html(template) for reference in new_references if (template := templates[reference]))
        yield ImportPage(
            processed=len(page.data),
            save=partial(
                _save_automations,
                context,
                automations,
                {ref: templates[ref] for ref in references},
                {segment_id: segments[segment_id] for segment_id in segment_ids},
            ),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _template_references(automation: dict[str, Any]) -> set[str]:
    references = set()
    for step in automation.get("steps") or []:
        if isinstance(step, dict) and step.get("type") == "send_email":
            reference = ((step.get("config") or {}).get("template") or {}).get("id")
            if reference:
                references.add(str(reference))
    return references


def _path_part(value: object) -> str:
    # Resend ids go into request paths, so `/` and a bare `.` or `..` must not move the request to another endpoint.
    part = quote(str(value), safe="")
    return part.replace(".", "%2E") if part in {".", ".."} else part


def _segment_references(automation: dict[str, Any]) -> set[str]:
    return {
        str(step["config"]["segment_id"])
        for step in automation.get("steps") or []
        if isinstance(step, dict)
        and step.get("type") == "add_to_segment"
        and isinstance(step.get("config"), dict)
        and step["config"].get("segment_id")
    }


def _read_segment_name(client: ResendClient, segment_id: str) -> str | None:
    try:
        return str(client.get(f"/segments/{_path_part(segment_id)}").get("name") or segment_id)
    except ResendAPIError as e:
        # A step can name a deleted segment. Its draft gets a note, and the rest of the import carries on.
        if e.status_code == 404:
            return None
        raise


def _read_template(client: ResendClient, reference: str) -> dict[str, Any] | None:
    try:
        return client.get(f"/templates/{_path_part(reference)}")
    except ResendAPIError as e:
        # A step can name a deleted template. Its draft gets a note, and the rest of the import carries on.
        if e.status_code == 404:
            return None
        raise


def _save_automations(
    context: ImportContext,
    automations: list[dict[str, Any]],
    templates: dict[str, dict[str, Any] | None],
    segments: dict[str, str | None],
) -> SavedPage:
    senders = _senders(context.team_id)
    emails = {
        reference: _imported_email(template, senders, context.images) if template else None
        for reference, template in templates.items()
    }
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    with defer_hog_flow_reloads(), reuse_import_access():
        for automation in automations:
            result = import_resend_automation(
                context.team_id,
                context.created_by_id,
                automation,
                emails,
                step_emails=_step_emails(automation, senders),
                segments={segment_id: segments[segment_id] for segment_id in _segment_references(automation)},
                # Automations run before the slow contact steps, so the contacts step fills the cohorts afterwards.
                segment_members_imported="contacts" in context.steps,
            )
            counts["already_present" if result.status == "skipped" else result.status] += 1
            items.append(
                ImportItem(
                    label=str(automation.get("name") or automation.get("id")),
                    status=result.status,
                    url=f"/workflows/{result.workflow_id}/workflow" if result.workflow_id else None,
                    notes=result.notes,
                )
            )
    return SavedPage(imported=counts["created"], counts=dict(counts), items=tuple(items))


def _imported_email(
    template: dict[str, Any], senders: Mapping[str, IntegrationRecord], images: TemplateImages | None = None
) -> ImportedEmail:
    converted = _converted(template, images or TemplateImages())
    content = _email_content(template, converted, senders, target="step")
    return ImportedEmail(
        subject=converted.subject,
        html=converted.html,
        text=converted.text,
        from_email=content.sender.address,
        from_name=content.sender.name,
        sender_integration_id=content.sender.record.id if content.sender.record else None,
        reply_to=content.email.get("replyTo", ""),
        notes=converted.notes,
        contact_variables=converted.contact_variables,
        sender_notes=content.sender_notes,
        subject_notes=content.subject_notes,
    )


def _step_emails(automation: dict[str, Any], senders: Mapping[str, IntegrationRecord]) -> dict[str, ImportedStepEmail]:
    """What each send email step overrides about its template, by step key."""
    overrides: dict[str, ImportedStepEmail] = {}
    for step in automation.get("steps") or []:
        config = step.get("config") if isinstance(step, dict) else None
        if not isinstance(config, dict) or step.get("type") != "send_email":
            continue
        if config.get("subject") or config.get("from") or config.get("reply_to"):
            overrides[str(step.get("key"))] = _step_email(config, senders)
    return overrides


def _step_email(config: dict[str, Any], senders: Mapping[str, IntegrationRecord]) -> ImportedStepEmail:
    subject = convert_text(str(config.get("subject") or ""), {}, is_html=False)
    notes: list[str] = []
    if subject.unsupported_tags:
        notes.append(
            f"PostHog can't convert {', '.join(subject.unsupported_tags)} in this step's subject, so it appears as "
            "plain text. Rewrite it in Liquid."
        )
    reply_to = config.get("reply_to")
    sender = _resolve_sender(config.get("from"), senders)
    if sender.raw_address and sender.record is None:
        notes.append(
            f"This step sends from {sender.raw_address}, which isn't a PostHog sender yet. Add it, then choose it here."
        )
    elif sender.record is not None and not sender.verified:
        notes.append(
            f"This step sends from {sender.raw_address}, which isn't verified in PostHog yet, so it can't send until "
            "it is."
        )
    return ImportedStepEmail(
        subject=subject.text,
        contact_variables=subject.contact_variables,
        from_email=sender.address,
        from_name=sender.name,
        sender_integration_id=sender.record.id if sender.record else None,
        reply_to=literal_liquid(", ".join(map(str, reply_to)) if isinstance(reply_to, list) else str(reply_to or "")),
        notes=tuple(notes),
    )


def _fetch_domains(
    client: ResendClient,
    context: ImportContext,
    checkpoint: StepCheckpoint | None,
    save: Callable[[ImportContext, list[dict[str, Any]]], SavedPage],
) -> Iterator[ImportPage]:
    for page in client.pages("/domains", _after(checkpoint)):
        details = [client.get(f"/domains/{_path_part(domain['id'])}") for domain in page.data if domain.get("id")]
        yield ImportPage(
            processed=len(page.data),
            save=partial(save, context, details),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _senders_by_domain(team_id: int) -> dict[str, list[IntegrationRecord]]:
    senders_by_domain: dict[str, list[IntegrationRecord]] = {}
    for sender in IntegrationManager.email.credentials.list(team_id):
        senders_by_domain.setdefault(str(sender.config.get("domain", "")).lower(), []).append(sender)
    return senders_by_domain


def _sender_url(senders: list[IntegrationRecord]) -> str:
    return f"/workflows/channels/email/{senders[0].id}" if senders else "/workflows/channels"


def _save_domains(context: ImportContext, domains: list[dict[str, Any]]) -> SavedPage:
    senders_by_domain = _senders_by_domain(context.team_id)
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for domain in domains:
        name = str(domain.get("name") or "")
        senders = senders_by_domain.get(name.lower(), [])
        ready = any(sender.config.get("verified") for sender in senders)
        notes: list[str] = []
        if not ready:
            notes.append(
                "Waiting for DNS. Check the records on this domain's page."
                if senders
                else "Add this domain in PostHog to get its DNS records."
            )
        if _uses_mail_from_label(domain, MAIL_FROM_DEFAULT):
            notes.append(
                f"Resend already uses the {MAIL_FROM_DEFAULT} subdomain here. Choose a different MAIL FROM subdomain "
                "in PostHog, or both tools will share one MX record and one of them will break."
            )
        counts["ready" if ready else "needs_setup"] += 1
        items.append(
            ImportItem(
                label=name,
                status="listed",
                url=_sender_url(senders),
                notes=tuple(notes),
            )
        )
    return SavedPage(imported=0, counts=dict(counts), items=tuple(items))


def _save_domain_setup(context: ImportContext, domains: list[dict[str, Any]]) -> SavedPage:
    """Add each domain Resend verified through the same path as adding one by hand, so its limits and checks apply.

    Templates and automations run after this step, so they find the new sender by the domain they send from.
    """
    # The page keeps the organization lock from its first sender, so taking a later domain's lock after it could
    # deadlock with someone adding that domain by hand, who takes the domain lock first.
    with connection.cursor() as cursor:
        for name in sorted({str(domain.get("name") or "").strip().lower() for domain in domains} - {""}):
            lock_sender_domain(cursor, name)
    senders_by_domain = _senders_by_domain(context.team_id)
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
        name = str(domain.get("name") or "").strip().lower()
        if not name:
            continue
        senders = senders_by_domain.get(name, [])
        if senders:
            ready = any(sender.config.get("verified") for sender in senders)
            counts["ready" if ready else "pending"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="skipped",
                    url=_sender_url(senders),
                    notes=() if ready else ("Already in PostHog. Publish its DNS records so PostHog can verify it.",),
                )
            )
            continue
        if domain.get("status") != "verified":
            counts["not_verified"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="listed",
                    url=_sender_url([]),
                    notes=(
                        "Resend hasn't verified this domain, so it wasn't added. Add it yourself if you send from it.",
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
                    url=_sender_url([]),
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
                    url=_sender_url([]),
                    notes=(
                        f"Your organization can have {MAX_UNVERIFIED_EMAIL_DOMAINS_PER_ORGANIZATION} domains waiting "
                        "for verification. Add this one once one of them verifies.",
                    ),
                )
            )
            continue
        except ValidationError as e:
            counts["failed"] += 1
            items.append(ImportItem(label=name, status="failed", url=_sender_url([]), notes=(_error_text(e),)))
            continue
        except (ClientError, BotoCoreError):
            logger.exception("resend_import_domain_setup_failed", team_id=context.team_id, domain=name)
            counts["failed"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="failed",
                    url=_sender_url([]),
                    notes=("PostHog couldn't add this domain. Import again later, or add it under Channels.",),
                )
            )
            continue
        senders_by_domain[name] = [sender]
        notes = ["Publish the DNS records below so PostHog can verify this domain."]
        # Another project in the organization may already have the domain, and then its label wins.
        mail_from = str(sender.config.get("mail_from_subdomain") or mail_from)
        if mail_from != MAIL_FROM_DEFAULT and _uses_mail_from_label(domain, MAIL_FROM_DEFAULT):
            notes.append(
                f"Resend already uses the {MAIL_FROM_DEFAULT} subdomain here, so PostHog uses {mail_from} for "
                "bounces instead."
            )
        counts["created"] += 1
        items.append(ImportItem(label=name, status="created", url=_sender_url([sender]), notes=tuple(notes)))
    return SavedPage(imported=counts["created"], counts=dict(counts), items=tuple(items))


def _free_mail_from_label(domain: dict[str, Any]) -> str:
    taken = {
        str(record.get("name", "")).split(".")[0].lower()
        for record in domain.get("records") or []
        if isinstance(record, dict)
    }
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


def _uses_mail_from_label(domain: dict[str, Any], label: str) -> bool:
    return any(
        isinstance(record, dict)
        and str(record.get("type", "")).upper() == "MX"
        and str(record.get("name", "")).split(".")[0].lower() == label
        for record in domain.get("records") or []
    )
