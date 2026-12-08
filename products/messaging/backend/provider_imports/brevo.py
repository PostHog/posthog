"""Imports blocked contacts, unsubscribes, consent groups, sending domains, templates, campaigns and contacts from Brevo.

The customer creates a restricted key that can only read, and the run keeps it only until it ends. A new import asks
for it again. Contacts become people only in the contacts step, matched by
email. The other contact steps read only who opted out.

Lists page by offset, oldest first, so a record added while a step runs lands at the end and a retried step continues
from the offset it saved.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils.dateparse import parse_datetime

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord

from products.messaging.backend.models.message_preferences import ALL_MESSAGE_PREFERENCE_CATEGORY_ID
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.provider_import_run import ImportProviderKey
from products.messaging.backend.models.transactional_email_key import lock_team_keys
from products.messaging.backend.provider_imports.base import (
    DomainSetupCheck,
    ImportContext,
    ImportCredentials,
    ImportCredentialsInvalid,
    ImportCredentialsMissing,
    ImportItem,
    ImportPage,
    ImportProvider,
    ImportProviderUnavailable,
    ImportSettingChoice,
    ImportSettingSpec,
    ImportStepSpec,
    ImportTooLarge,
    SavedPage,
    StepCheckpoint,
    UnknownImportStep,
)
from products.messaging.backend.provider_imports.brevo_templates import convert_email, convert_text, property_name
from products.messaging.backend.provider_imports.contacts import (
    CONTACT_COUNT_LABELS,
    MAX_CONTACT_MEMBERSHIPS,
    TOO_MANY_CONTACTS_MESSAGE,
    ContactCollector,
    ContactList,
    new_people_page,
    new_people_step,
    save_contact_lists,
)
from products.messaging.backend.provider_imports.domain_setup import (
    ProviderDomain,
    can_add,
    domain_setup_step,
    plan_domain_setup,
    save_domain_setup,
    sender_url,
    senders_by_domain,
)
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.provider_imports.imported_senders import apply_sender
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.services.brevo_client import (
    BrevoAPIError,
    BrevoClient,
    BrevoFeatureOff,
    BrevoKeyCannotRead,
    BrevoKeyRejected,
    BrevoRateLimited,
    BrevoResponseTooLarge,
)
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
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH

# The key check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
MISSING_KEY_MESSAGE = "Enter your Brevo API key. PostHog doesn't keep it between imports."
EXPIRED_KEY_MESSAGE = "PostHog deleted the Brevo API key when this import ended. Start a new import."
INVALID_KEY_MESSAGE = (
    "Brevo rejected this API key. Check that you copied all of it and that it's still active on your Brevo API keys "
    "page."
)
SMTP_KEY_MESSAGE = (
    "This is a Brevo SMTP key, which can only send email. Create an API key on the API keys tab instead, and try again."
)
READ_PERMISSIONS = "Account, Contacts, Email campaigns and Transactional email"
TOO_LITTLE_ACCESS_MESSAGE = (
    f"This Brevo API key can't read all of the data this import needs. Give it Read access to {READ_PERMISSIONS} on "
    "your Brevo API keys page, and try again."
)
RATE_LIMITED_MESSAGE = "Brevo asked PostHog to slow down. Try again in a few minutes."
SMTP_KEY_PREFIX = "xsmtpsib-"
_API_KEY = re.compile(r"xkeysib-[A-Za-z0-9-]{20,200}")
NOT_A_BREVO_KEY_MESSAGE = (
    "This doesn't look like a Brevo API key, which starts with xkeysib-. Check that you copied the whole key and "
    "nothing else."
)
IMPORT_TAG = "imported-from-brevo"
CATEGORY_KEY_PREFIX = "brevo_consent_"
# Each list becomes its own cohort, and the contacts step saves them all in one transaction.
MAX_LISTS = 500
TOO_MANY_LISTS_MESSAGE = (
    f"This account has more than {MAX_LISTS} lists, more than one import takes. Upload the lists you need as CSV "
    "files instead."
)
CONTACTS_PAGE_SIZE = 1000
LISTS_PAGE_SIZE = 50
CONSENT_GROUPS_PAGE_SIZE = 50
# The opt-out step writes a preference for each contact and group a contact didn't join, so a page of contacts writes
# up to this many times its size.
MAX_CONSENT_GROUPS = 100
TOO_MANY_CONSENT_GROUPS_MESSAGE = (
    f"This Brevo account has more than {MAX_CONSENT_GROUPS} consent groups, more than one import takes. Contact "
    "support to import it."
)
_MAX_NOTED_DOMAINS = 10
BLOCKED_PAGE_SIZE = 100
BLOCKED_BATCH_SIZE = 1000
# Brevo lists an address once per sender, so the step reads the whole list to keep each address's strongest reason.
# This keeps that list within a worker's memory.
MAX_BLOCKED_ENTRIES = 500_000
TOO_MANY_BLOCKED_MESSAGE = (
    "This Brevo account has more blocked contacts than PostHog can import at once. Contact support to import it."
)
# A template or campaign response holds each one's whole HTML, so pages stay small.
EMAILS_PAGE_SIZE = 50
# A page keeps every converted email until it saves, so one email can't grow it past what a worker holds.
MAX_CONVERTED_HTML_CHARS = 2_000_000
# Attributes Brevo computes or shares across contacts rather than storing on each one.
SKIPPED_ATTRIBUTE_CATEGORIES = frozenset({"calculated", "global", "transactional"})
CAMPAIGNS_SETTING = "campaigns"
UNSENT_CAMPAIGNS = "unsent"
RECENT_CAMPAIGNS = "recent"
ALL_CAMPAIGNS = "all"
RECENT_DAYS = 90
UNSENT_STATUSES = frozenset({"draft", "queued", "suspended", "in_review", "inReview"})

_SUPPRESSIONS: dict[str, tuple[SuppressionSource, str]] = {
    "hardBounce": (SuppressionSource.BOUNCE, "Imported from Brevo (hard bounce)"),
    "contactFlaggedAsSpam": (SuppressionSource.COMPLAINT, "Imported from Brevo (spam complaint)"),
    "adminBlocked": (SuppressionSource.MANUAL, "Imported from Brevo (blocked by your team)"),
}
# Brevo lists a contact who unsubscribed from its transactional email here, and stops that email to them. An opt-out
# only stops marketing email in PostHog, so the address is suppressed too.
_UNKNOWN_REASON_SUPPRESSION = (SuppressionSource.MANUAL, "Imported from Brevo (blocked)")
_UNSUBSCRIBED_SUPPRESSION = (SuppressionSource.MANUAL, "Imported from Brevo (unsubscribed from transactional email)")
# Every reason here blocks all email, so the strongest one names the row. A complaint wins because removing it asks for
# confirmation, and a hard bounce wins over a block by the team because the address can't receive mail at all.
_SUPPRESSION_RANK = {SuppressionSource.COMPLAINT: 3, SuppressionSource.BOUNCE: 2, SuppressionSource.MANUAL: 1}
_UNSUBSCRIBED_REASONS = frozenset({"unsubscribedViaEmail", "unsubscribedViaApi", "unsubscribedViaMA"})


class BrevoImportProvider(ImportProvider):
    key = ImportProviderKey.BREVO.value
    label = ImportProviderKey.BREVO.label
    retains_credentials = False
    resumes_after_failure = True
    api_key_label = "Brevo API key"
    api_key_help = (
        f"Create a restricted key with Read access to {READ_PERMISSIONS}. PostHog only reads from your "
        "account, deletes the key as soon as the import ends, and asks for it again next time."
    )
    api_key_url = "https://app.brevo.com/settings/keys/api"
    not_imported = (
        "Automations, SMS and WhatsApp campaigns, webhooks, send history and stats stay in Brevo. Images in your "
        "templates still load from Brevo, so copy them before you close your account."
    )
    next_steps = (
        "Add each sending domain in PostHog, unless the import added it, and publish its DNS records. PostHog signs "
        "mail with its own keys, so this needs new records. Leave your Brevo records in place, because both tools can "
        "sign mail for one domain while you move.",
        "Open each template with notes and fix what they mention, then send yourself a test.",
        "Brevo fills {{ contact.FIRSTNAME }} and other attributes from the contact. PostHog reads them from the person "
        "properties of the same name, and first_name and last_name for FIRSTNAME and LASTNAME. The Contacts step fills "
        "these in. Send them to PostHog for people who join later.",
        "Make a template transactional and change your app to send it through PostHog. Start with a low-risk email "
        "and move the rest one at a time.",
        "If you send a lot of email, move it over several days. Mailbox providers slow down mail from a sender "
        "whose volume jumps.",
        "Once nothing sends through Brevo, remove its DNS records and delete the API key you created for this import.",
    )
    settings = (
        ImportSettingSpec(
            key=CAMPAIGNS_SETTING,
            label="Campaigns",
            help="Each campaign you import becomes a draft template in PostHog. None of them send on their own.",
            choices=(
                ImportSettingChoice(value=UNSENT_CAMPAIGNS, label="Drafts, paused and scheduled campaigns"),
                ImportSettingChoice(
                    value=RECENT_CAMPAIGNS, label=f"Those, and campaigns sent in the last {RECENT_DAYS} days"
                ),
                ImportSettingChoice(value=ALL_CAMPAIGNS, label="Every campaign"),
            ),
            default=UNSENT_CAMPAIGNS,
        ),
    )
    steps = (
        ImportStepSpec(
            key="consent_groups",
            label="Consent groups",
            description=(
                "Creates a marketing message category for each Brevo consent group. Brevo sends a group's campaigns "
                "only to contacts who joined it, so Unsubscribed contacts opts everyone else out of its category."
            ),
            count_labels=(
                ("created", "New categories"),
                ("matched", "Matched an existing category"),
                ("already_present", "Already in PostHog, left as they are"),
            ),
        ),
        ImportStepSpec(
            key="blocked_contacts",
            label="Blocked contacts",
            description=(
                "Adds every address Brevo blocks from transactional email to your PostHog suppression list, and opts "
                "out the ones who unsubscribed."
            ),
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("complained", "Spam complaints, which block all email"),
                ("manual", "Blocked by your team or unsubscribed from transactional email, which block all email"),
                ("unsubscribed", "Unsubscribed, now also opted out of all marketing email"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
            ),
        ),
        ImportStepSpec(
            key="opt_outs",
            label="Unsubscribed contacts",
            description=(
                "Opts contacts Brevo blocklisted out of all marketing email, and out of each consent group they "
                "haven't joined, by email address. This works whether or not you import the contacts as people. "
                "People added to PostHog later don't get these consent group opt-outs."
            ),
            count_labels=(
                ("opted_out", "People with a new opt-out"),
                ("already_present", "Already in PostHog, left as they are"),
                ("subscribed", "Still subscribed, not imported"),
                (
                    "no_consent_choices",
                    "Brevo sent no consent group choices for them, so they're opted out of every consent group",
                ),
            ),
        ),
        domain_setup_step("Brevo", "Templates from this import use it, and can send once PostHog verifies it."),
        ImportStepSpec(
            key="templates",
            label="Templates",
            description=(
                "Copies each transactional template into your PostHog library, with Brevo's tags converted to Liquid, "
                "and notes anything to review. Templates you already have here stay as they are."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("no_content", "Skipped because they have no content"),
                ("too_large", "Skipped because they have too many Brevo tags"),
            ),
        ),
        ImportStepSpec(
            key="campaigns",
            label="Campaigns",
            description=(
                "Copies each email campaign into your PostHog library as a draft template, with Brevo's tags converted "
                "to Liquid."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("no_content", "Skipped because they have no content"),
                ("too_large", "Skipped because they have too many Brevo tags"),
                ("not_selected", "Not imported, because of the campaigns you chose"),
            ),
        ),
        ImportStepSpec(
            key="domains",
            label="Sending domains",
            description=(
                "Lists your Brevo domains and which of them can already send from PostHog. Domains can't be copied, "
                "because PostHog signs mail with its own keys, so each one needs new DNS records."
            ),
            count_labels=(("ready", "Ready to send from PostHog"), ("needs_setup", "Need new DNS records")),
        ),
        # Needs the opt-out steps in the same run and before it, so no imported contact can be sent marketing email
        # they left in Brevo.
        ImportStepSpec(
            key="contacts",
            label="Contacts",
            description=(
                "Matches each contact to a person in PostHog by email and copies their attributes where PostHog has no "
                "value. Fills a cohort with all your contacts and one for each list. Blocklisted contacts, and "
                "contacts who left a list, stay out. Needs Blocked contacts and Unsubscribed contacts selected too, "
                "so no one who left in Brevo gets marketing email."
            ),
            count_labels=CONTACT_COUNT_LABELS,
            requires=("blocked_contacts", "opt_outs"),
            requires_fresh=True,
            needs=("blocked_contacts", "opt_outs"),
            counts_as_events=True,
        ),
        new_people_step("Brevo"),
    )

    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        client = _checking_client(api_key)
        with _translated_errors():
            client.get("/account")
        return ImportCredentials(api_key=_clean_key(api_key))

    def check_domain_setup(
        self, team_id: int, organization_id: str, api_key: str | None, settings: Mapping[str, str]
    ) -> DomainSetupCheck:
        client = _checking_client(api_key)
        with _translated_errors():
            domains = _domains(client)
        team_domains = set(senders_by_domain(team_id))
        return plan_domain_setup(
            organization_id,
            [domain.name for domain in domains if domain.verified and can_add(domain.name, team_domains)],
        )

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_KEY_MESSAGE)
        client = BrevoClient(context.api_key)
        with _translated_errors():
            match step:
                case "consent_groups":
                    yield from _fetch_consent_groups(client, context)
                case "blocked_contacts":
                    yield from _fetch_blocked_contacts(client, context, checkpoint)
                case "opt_outs":
                    yield from _fetch_opt_outs(client, context, checkpoint)
                case "templates":
                    yield from _fetch_templates(client, context, checkpoint)
                case "campaigns":
                    yield from _fetch_campaigns(client, context, checkpoint)
                case "domains":
                    domains = _domains(client)
                    yield ImportPage(processed=len(domains), save=partial(_save_domains, context, domains))
                case "domain_setup":
                    domains = _domains(client)
                    yield ImportPage(processed=len(domains), save=partial(save_domain_setup, context, domains, "Brevo"))
                case "contacts":
                    yield from _fetch_contacts(client, context)
                case "new_people":
                    yield ImportPage(processed=0, save=new_people_page)
                case _:
                    raise UnknownImportStep(f"Brevo has no import step named {step}.")


def _ip_guidance() -> str:
    # Brevo refuses a key used from an IP address the account hasn't authorized. PostHog calls Brevo from its static
    # addresses, so the account can authorize those and keep the restriction on.
    addresses = settings.PUBLIC_EGRESS_IP_ADDRESSES
    if addresses:
        return (
            "If your Brevo account only accepts API calls from authorized IP addresses, add PostHog's to that list: "
            f"{', '.join(addresses)}. Then try again."
        )
    return (
        "If your Brevo account only accepts API calls from authorized IP addresses, contact PostHog support for the "
        "addresses to add to that list."
    )


def _clean_key(api_key: str | None) -> str:
    return (api_key or "").strip()


def _checking_client(api_key: str | None) -> BrevoClient:
    key = _clean_key(api_key)
    if not key:
        raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
    if key.startswith(SMTP_KEY_PREFIX):
        raise ImportCredentialsInvalid(SMTP_KEY_MESSAGE)
    # Anything else, such as a PostHog key pasted by mistake, never leaves PostHog.
    if not _API_KEY.fullmatch(key):
        raise ImportCredentialsInvalid(NOT_A_BREVO_KEY_MESSAGE)
    return BrevoClient(key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0)


@contextmanager
def _translated_errors() -> Iterator[None]:
    try:
        yield
    except BrevoKeyRejected as e:
        raise ImportCredentialsInvalid(f"{INVALID_KEY_MESSAGE} {_ip_guidance()}") from e
    except BrevoKeyCannotRead as e:
        raise ImportCredentialsInvalid(TOO_LITTLE_ACCESS_MESSAGE) from e
    except BrevoRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except BrevoResponseTooLarge as e:
        raise ImportTooLarge(str(e)) from e
    except BrevoAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


def _offset(checkpoint: StepCheckpoint | None) -> int:
    return int(checkpoint.get("offset", 0)) if checkpoint else 0


def _next_checkpoint(next_offset: int | None) -> StepCheckpoint | None:
    return {"offset": next_offset} if next_offset is not None else None


def _text(value: Any) -> str:
    return value.replace("\x00", "").strip() if isinstance(value, str) else ""


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _category_key(group_id: Any) -> str:
    return f"{CATEGORY_KEY_PREFIX}{group_id}"[:64]


def _to_category(group: Mapping[str, Any]) -> ImportedCategory | None:
    group_id = group.get("id")
    if group_id in (None, ""):
        return None
    return ImportedCategory(
        key=_category_key(group_id),
        name=(_text(group.get("name")) or str(group_id))[:128],
        description=_text(group.get("description")),
        # Brevo's description is for the account's team, so recipients don't see it until someone writes one for them.
        public_description="",
    )


def _consent_groups(client: BrevoClient) -> list[dict[str, Any]] | None:
    """Every consent group, or None when the account has them turned off."""
    try:
        return [
            group
            for page in client.pages(
                "/contacts/consent-groups",
                "consentGroups",
                limit=CONSENT_GROUPS_PAGE_SIZE,
                total_key="total",
                sortable=False,
            )
            for group in page.items
            if isinstance(group, dict)
        ]
    except BrevoFeatureOff:
        return None


def _fetch_consent_groups(client: BrevoClient, context: ImportContext) -> Iterator[ImportPage]:
    groups = _consent_groups(client)
    yield ImportPage(processed=len(groups or []), save=partial(_save_consent_groups, context, groups))


def _save_consent_groups(context: ImportContext, groups: list[dict[str, Any]] | None) -> SavedPage:
    if groups is None:
        return SavedPage(
            imported=0,
            items=(
                ImportItem(
                    label="Consent groups",
                    status="skipped",
                    notes=("Consent groups are turned off in this Brevo account, so there's nothing to import.",),
                ),
            ),
        )
    categories = [category for category in map(_to_category, groups) if category]
    result = import_categories(context.team_id, categories, context.created_by_id, context.category_matches)
    return SavedPage(
        imported=result.created,
        category_matches=result.matches,
        counts={"created": result.created, "matched": result.matched, "already_present": result.already_present},
    )


@frozen(frozen=False)
class _BlockedAddress:
    suppression: ImportedSuppression | None = None
    # Spelled as Brevo has them, because an opt-out matches the address a send names exactly.
    unsubscribed: set[str] = field(default_factory=set)
    # Brevo names a sender on a block that applies to that sender only, and none on one for the whole account.
    blocked_for_all_senders: bool = False


@frozen
class _BlockedList:
    by_address: dict[str, _BlockedAddress]
    invalid: int


def _read_blocked_contacts(client: BrevoClient) -> _BlockedList:
    by_address: dict[str, _BlockedAddress] = {}
    read = invalid = 0
    for page in client.pages("/smtp/blockedContacts", "contacts", limit=BLOCKED_PAGE_SIZE):
        read += len(page.items)
        if read > MAX_BLOCKED_ENTRIES:
            raise ImportTooLarge(TOO_MANY_BLOCKED_MESSAGE)
        for entry in page.items:
            reason = entry.get("reason")
            code = str(reason.get("code") or "") if isinstance(reason, dict) else ""
            email = normalized_email(entry.get("email"))
            if email is None:
                invalid += 1
                continue
            blocked = by_address.setdefault(email, _BlockedAddress())
            if code in _UNSUBSCRIBED_REASONS:
                if exact := exact_email(entry.get("email")):
                    blocked.unsubscribed.add(exact)
            # Brevo's reason is optional, and an address it lists without one is still blocked.
            source, text = (
                _UNSUBSCRIBED_SUPPRESSION
                if code in _UNSUBSCRIBED_REASONS
                else _SUPPRESSIONS.get(code, _UNKNOWN_REASON_SUPPRESSION)
            )
            # A hard bounce means the address takes no mail at all, whichever sender Brevo names on it.
            blocked.blocked_for_all_senders = (
                blocked.blocked_for_all_senders or code == "hardBounce" or not _text(entry.get("senderEmail"))
            )
            current = blocked.suppression
            if current is None or _SUPPRESSION_RANK[source] > _SUPPRESSION_RANK[current.source]:
                # Brevo lists an address here only when it blocks transactional email to it.
                blocked.suppression = ImportedSuppression(
                    identifier=email,
                    source=source,
                    reason=text,
                    suppressed_at=_timestamp(entry.get("blockedAt")),
                    blocks_transactional=True,
                )
    return _BlockedList(by_address=by_address, invalid=invalid)


def _fetch_blocked_contacts(
    client: BrevoClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    blocked = _read_blocked_contacts(client)
    # A retry saves every address again, because Brevo may have blocked one that sorts before where the last attempt
    # stopped. Saving an address twice changes nothing.
    addresses = sorted(blocked.by_address)
    # A resumed step counted the invalid entries and named the blocked domains in its first batch already.
    invalid = blocked.invalid if checkpoint is None else 0
    domains = _blocked_domains(client) if checkpoint is None else []
    if not addresses:
        yield ImportPage(processed=invalid, save=partial(_save_blocked_contacts, context, [], invalid, domains))
        return
    for start in range(0, len(addresses), BLOCKED_BATCH_SIZE):
        batch = addresses[start : start + BLOCKED_BATCH_SIZE]
        first = start == 0
        yield ImportPage(
            processed=len(batch) + (invalid if first else 0),
            save=partial(
                _save_blocked_contacts,
                context,
                [blocked.by_address[address] for address in batch],
                invalid if first else 0,
                domains if first else [],
            ),
            checkpoint=None if start + BLOCKED_BATCH_SIZE >= len(addresses) else {"after_address": batch[-1]},
        )


def _blocked_domains(client: BrevoClient) -> list[str]:
    domains = client.get("/smtp/blockedDomains").get("domains") or []
    return [name for domain in domains if (name := _text(domain).lower())]


def _save_blocked_contacts(
    context: ImportContext, entries: list[_BlockedAddress], invalid: int, domains: list[str]
) -> SavedPage:
    suppressions = [entry.suppression for entry in entries if entry.suppression is not None]
    unsubscribed = {email for entry in entries for email in entry.unsubscribed}
    result = import_suppressions(context.team_id, suppressions, context.created_by_id)
    opted_out = import_opt_outs(
        context.team_id, {email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for email in unsubscribed}, context.created_by_id
    )
    # PostHog can't block an address for one sender, so these are named.
    widened = sum(1 for entry in entries if entry.suppression is not None and not entry.blocked_for_all_senders)
    items: list[ImportItem] = []
    if widened:
        items.append(
            ImportItem(
                label="Blocked for some senders in Brevo",
                status="listed",
                notes=(
                    f"Brevo blocks {widened} of these addresses for some senders only. PostHog can't block an address "
                    "for one sender, so it blocks them for every sender.",
                ),
            )
        )
    if domains:
        shown = ", ".join(domains[:_MAX_NOTED_DOMAINS])
        if len(domains) > _MAX_NOTED_DOMAINS:
            shown += f" and {len(domains) - _MAX_NOTED_DOMAINS} more"
        items.append(
            ImportItem(
                label="Blocked domains",
                status="skipped",
                notes=(
                    f"Brevo blocks all transactional email to these domains: {shown}. PostHog can't block a whole "
                    "domain, so it still sends to addresses there. Keep them out of your sends before you switch.",
                ),
            )
        )
    return SavedPage(
        imported=result.total_added + opted_out,
        items=tuple(items),
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "complained": result.added.get(SuppressionSource.COMPLAINT, 0),
            "manual": result.added.get(SuppressionSource.MANUAL, 0),
            "unsubscribed": opted_out,
            "already_present": result.already_present + len(unsubscribed) - opted_out,
            "invalid": invalid,
        },
    )


def _fetch_opt_outs(
    client: BrevoClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    listed = _consent_groups(client)
    # With consent groups turned off, a contact's old choices name groups no recipient can pick anymore.
    groups = (
        None if listed is None else {str(group.get("id")): group for group in listed if group.get("id") is not None}
    )
    if groups is not None and len(groups) > MAX_CONSENT_GROUPS:
        raise ImportTooLarge(TOO_MANY_CONSENT_GROUPS_MESSAGE)
    last_id = checkpoint.get("last_id") if checkpoint else None
    for page in _contact_pages_after(client, _offset(checkpoint), None if last_id is None else str(last_id)):
        yield ImportPage(
            processed=len(page.contacts),
            save=partial(_save_opt_outs, context, page.contacts, groups),
            checkpoint=page.checkpoint,
        )


@frozen
class _ContactsPage:
    contacts: list[dict[str, Any]]
    checkpoint: StepCheckpoint | None


def _contact_id(contact: Any) -> str | None:
    return str(contact["id"]) if isinstance(contact, dict) and contact.get("id") is not None else None


@frozen
class _ContactsAt:
    contacts: list[dict[str, Any]]
    # How many contacts the account holds, or None when Brevo leaves it out.
    count: int | None


def _contacts_at(client: BrevoClient, offset: int) -> _ContactsAt:
    body = client.get("/contacts", {"sort": "asc", "limit": CONTACTS_PAGE_SIZE, "offset": offset})
    contacts = body.get("contacts") or []
    if not isinstance(contacts, list):
        raise BrevoAPIError("Brevo sent an unexpected response for /contacts.")
    count = body.get("count")
    return _ContactsAt(contacts=contacts, count=count if isinstance(count, int) else None)


def _offset_after(client: BrevoClient, position: int, last_id: str) -> tuple[int, str | None]:
    # A deleted contact only moves later ones back, so the last contact read is somewhere before where it was.
    while position > 0:
        start = max(position - CONTACTS_PAGE_SIZE, 0)
        for index, contact in enumerate(_contacts_at(client, start).contacts[: position - start]):
            if _contact_id(contact) == last_id:
                return start + index + 1, last_id
        position = start
    # It was deleted too. Saving an opt-out twice changes nothing, so the scan starts over.
    return 0, None


def _contact_pages_after(client: BrevoClient, offset: int, last_id: str | None) -> Iterator[_ContactsPage]:
    """Contacts from `offset` on, oldest first, with where to continue after each page.

    Brevo pages contacts by offset only, and deleting a contact already read moves every later one back. So each page
    starts at the last contact read, to check it's still there."""
    while True:
        start = offset - 1 if last_id is not None and offset > 0 else offset
        page = _contacts_at(client, start)
        contacts = page.contacts
        if start < offset:
            if not contacts or _contact_id(contacts[0]) != last_id:
                offset, last_id = _offset_after(client, start, last_id or "")
                continue
            fresh = contacts[1:]
        else:
            fresh = contacts
        # A short page ends the scan only when Brevo's count agrees, so no opt-out after it goes unread.
        done = len(contacts) < CONTACTS_PAGE_SIZE and (page.count is None or start + len(contacts) >= page.count)
        if not fresh and not done:
            raise BrevoAPIError(f"Brevo sent no new contacts at offset {offset} while counting {page.count}.")
        if fresh:
            offset += len(fresh)
            last_id = _contact_id(fresh[-1])
        if fresh or done:
            checkpoint: StepCheckpoint | None = None
            if not done:
                checkpoint = {"offset": offset} if last_id is None else {"offset": offset, "last_id": last_id}
            yield _ContactsPage(contacts=fresh, checkpoint=checkpoint)
        if done:
            return


def _groups_not_joined(contact: Mapping[str, Any], groups: Mapping[str, dict[str, Any]]) -> list[str]:
    """The consent groups Brevo wouldn't send this contact: those they left, and those they never joined."""
    statuses = {
        str(choice.get("id")): choice.get("status")
        for choice in contact.get("consentGroups") or []
        if isinstance(choice, dict) and choice.get("id") is not None
    }
    left = [group_id for group_id, status in statuses.items() if status == "unsubscribed"]
    return list(dict.fromkeys([*left, *(group_id for group_id in groups if statuses.get(group_id) != "subscribed")]))


def _save_opt_outs(
    context: ImportContext, contacts: list[dict[str, Any]], groups: Mapping[str, dict[str, Any]] | None
) -> SavedPage:
    blocklisted: dict[str, list[str]] = {}
    left: dict[str, list[str]] = {}
    no_choices = 0
    for contact in contacts:
        email = exact_email(contact.get("email"))
        if email is None:
            continue
        if contact.get("emailBlacklisted") is True:
            blocklisted[email] = [ALL_MESSAGE_PREFERENCE_CATEGORY_ID]
        elif groups is not None and (group_ids := _groups_not_joined(contact, groups)):
            left[email] = group_ids
            # Without choices there's no proof the contact joined a group, so they're opted out, and the count says so.
            if not isinstance(contact.get("consentGroups"), list):
                no_choices += 1
    category_matches: Mapping[str, str] = {}
    if left:
        # A contact's choice may name a group the list no longer shows, so its id stands in for its name.
        categories = {
            category.key: category
            for group_ids in left.values()
            for group_id in group_ids
            if (category := _to_category((groups or {}).get(group_id) or {"id": group_id}))
        }
        result = import_categories(
            context.team_id, categories.values(), context.created_by_id, context.category_matches
        )
        category_matches = result.matches
        for email, group_ids in left.items():
            blocklisted[email] = [
                category_id for group_id in group_ids if (category_id := result.ids_by_key.get(_category_key(group_id)))
            ]
    changed = import_opt_outs(context.team_id, blocklisted, context.created_by_id)
    return SavedPage(
        imported=changed,
        category_matches=category_matches,
        counts={
            "opted_out": changed,
            "already_present": len(blocklisted) - changed,
            "subscribed": len(contacts) - len(blocklisted),
            "no_consent_choices": no_choices,
        },
    )


@frozen
class _Attribute:
    category: str
    # Brevo stores a category attribute as a number, and shows the label it maps to.
    labels: Mapping[int, str]


def _attributes(client: BrevoClient) -> dict[str, _Attribute]:
    attributes = client.get("/contacts/attributes").get("attributes") or []
    return {
        str(attribute.get("name")): _Attribute(
            category=str(attribute.get("category") or ""),
            labels={
                option["value"]: str(option.get("label") or option["value"])
                for option in attribute.get("enumeration") or []
                if isinstance(option, dict) and isinstance(option.get("value"), int)
            },
        )
        for attribute in attributes
        if isinstance(attribute, dict) and attribute.get("name")
    }


def _properties(contact: Mapping[str, Any], attributes: Mapping[str, _Attribute]) -> dict[str, Any]:
    values = contact.get("attributes")
    if not isinstance(values, dict):
        return {}
    properties: dict[str, Any] = {}
    for name, value in values.items():
        attribute = attributes.get(str(name))
        if attribute is not None and attribute.category in SKIPPED_ATTRIBUTE_CATEGORIES:
            continue
        if attribute is not None and isinstance(value, int) and value in attribute.labels:
            value = attribute.labels[value]
        elif isinstance(value, list):
            value = ", ".join(str(item) for item in value if isinstance(item, str | int | float))
        properties.setdefault(property_name(str(name)), value)
    return properties


def _lists(client: BrevoClient) -> list[dict[str, Any]]:
    lists: list[dict[str, Any]] = []
    for page in client.pages("/contacts/lists", "lists", limit=LISTS_PAGE_SIZE):
        for contact_list in page.items:
            if not isinstance(contact_list, dict) or contact_list.get("id") is None:
                continue
            if len(lists) >= MAX_LISTS:
                raise ImportTooLarge(TOO_MANY_LISTS_MESSAGE)
            lists.append(contact_list)
    return lists


def _list_ids(contact: Mapping[str, Any], key: str) -> set[str]:
    return {str(list_id) for list_id in contact.get(key) or [] if isinstance(list_id, int | str)}


# Brevo's account ids are short hex strings, and its user ids are numbers.
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


@frozen
class _Account:
    id: str
    name: str


def _account(client: BrevoClient) -> _Account:
    """Which Brevo account the key belongs to. Its cohorts are found again by this id, so importing another account
    into the same project fills cohorts of its own instead of replacing this one's people."""
    body = client.get("/account")
    organization_id, user_id = body.get("organization_id"), body.get("user_id")
    account_id = str(organization_id) if isinstance(organization_id, str) and organization_id else ""
    if not account_id and isinstance(user_id, int) and not isinstance(user_id, bool):
        account_id = f"user-{user_id}"
    if not _ACCOUNT_ID.fullmatch(account_id):
        raise BrevoAPIError("Brevo didn't say which account this API key belongs to.")
    return _Account(id=account_id, name=_text(body.get("companyName"))[:MAX_SOURCE_NAME_LENGTH])


def _fetch_contacts(client: BrevoClient, context: ImportContext) -> Iterator[ImportPage]:
    # Each list's cohort fills in one go, so the step reads every contact before it saves, and a retry reads them again.
    account = _account(client)
    attributes = _attributes(client)
    lists = _lists(client)
    list_names = {str(contact_list["id"]): _text(contact_list.get("name")) for contact_list in lists}
    contacts = ContactCollector()
    members: dict[str, list[dict[str, str]]] = {list_id: [] for list_id in list_names}
    left_list: dict[str, set[str]] = {list_id: set() for list_id in list_names}
    blocklisted: set[str] = set()
    # Spelled as Brevo has them, because an opt-out matches the address a send names exactly.
    blocklisted_spellings: set[str] = set()
    memberships = 0
    read = 0
    for page in client.pages("/contacts", "contacts", limit=CONTACTS_PAGE_SIZE):
        read += len(page.items)
        for contact in page.items:
            row = contacts.add(contact.get("email"), _properties(contact, attributes))
            if row is None:
                continue
            address = row["email"].lower()
            if contact.get("emailBlacklisted") is True:
                blocklisted.add(address)
                if exact := exact_email(contact.get("email")):
                    blocklisted_spellings.add(exact)
            left = _list_ids(contact, "listUnsubscribed")
            for list_id in _list_ids(contact, "listIds") & members.keys():
                memberships += 1
                if memberships > MAX_CONTACT_MEMBERSHIPS:
                    raise ImportTooLarge(TOO_MANY_CONTACTS_MESSAGE)
                members[list_id].append(row)
                # Only a list's own rows can leave its cohort, which keeps this within the memberships limit.
                if list_id in left:
                    left_list[list_id].add(address)
    contact_lists = []
    for list_id, name in list_names.items():
        # A contact listed twice in one list would count twice.
        rows = tuple({id(row): row for row in members[list_id]}.values())
        contact_lists.append(
            ContactList(
                cohort_name=f"{(name or list_id)[:MAX_SOURCE_NAME_LENGTH]} (from Brevo)",
                # Finds the cohort again on a rerun, so it must not change.
                cohort_description=f"Imported from Brevo list {list_id} of account {account.id}.",
                source=f'the Brevo list "{name or list_id}"',
                rows=rows,
                # Only the list's own rows, so the blocklist isn't copied into every list.
                non_members=frozenset(
                    address
                    for row in rows
                    if (address := row["email"].lower()) in blocklisted or address in left_list[list_id]
                ),
            )
        )
    everyone = ContactList(
        cohort_name=f"Brevo contacts ({account.name or account.id})",
        cohort_description=f"Imported from Brevo contacts of account {account.id}.",
        source="your Brevo contacts",
        rows=contacts.everyone,
        non_members=frozenset(blocklisted),
        repeats_merged=contacts.repeats_merged,
        invalid_skipped=contacts.invalid_skipped,
    )
    yield ImportPage(
        processed=read,
        # A contact who unsubscribed after the opt-out scan read them is opted out with this save, before their person
        # update is sent, so a workflow that update triggers can't email them.
        save=partial(
            save_contact_lists,
            context,
            everyone,
            contact_lists,
            contacts.other_spellings,
            opt_outs={email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for email in blocklisted_spellings},
        ),
    )


def _domains(client: BrevoClient) -> list[ProviderDomain]:
    domains = client.get("/senders/domains").get("domains") or []
    return [
        ProviderDomain(name=name, verified=domain.get("verified") is True)
        for domain in domains
        if isinstance(domain, dict) and (name := _text(domain.get("domain_name")).lower())
    ]


def _save_domains(context: ImportContext, domains: list[ProviderDomain]) -> SavedPage:
    by_domain = senders_by_domain(context.team_id)
    counts: Counter[str] = Counter()
    items: list[ImportItem] = []
    for domain in domains:
        senders = by_domain.get(domain.name, [])
        ready = any(sender.config.get("verified") for sender in senders)
        counts["ready" if ready else "needs_setup"] += 1
        notes = (
            ()
            if ready
            else (
                "Waiting for DNS. Check the records on this domain's page."
                if senders
                else "Add this domain in PostHog to get its DNS records.",
            )
        )
        items.append(ImportItem(label=domain.name, status="listed", url=sender_url(senders), notes=notes))
    return SavedPage(imported=0, counts=dict(counts), items=tuple(items))


@frozen
class _Email:
    """A Brevo template or campaign, before it becomes a PostHog template."""

    key: str
    label: str
    subject: str
    html: str
    from_email: str = ""
    from_name: str = ""
    reply_to: str = ""
    preview: str = ""
    description: str = ""
    notes: tuple[str, ...] = ()
    transactional: bool = False


@frozen
class _BrevoSender:
    email: str = ""
    name: str = ""


def _sender(item: Mapping[str, Any]) -> _BrevoSender:
    sender = item.get("sender")
    if not isinstance(sender, dict):
        return _BrevoSender()
    return _BrevoSender(email=_text(sender.get("email")), name=_text(sender.get("name")))


def _template_email(template: Mapping[str, Any]) -> _Email:
    template_id = template.get("id")
    sender = _sender(template)
    notes: list[str] = []
    if template.get("isActive") is False:
        notes.append("This template is inactive in Brevo.")
    return _Email(
        key=f"brevo-{template_id}",
        label=(_text(template.get("name")) or f"Brevo template {template_id}")[:400],
        subject=_text(template.get("subject")),
        html=str(template.get("htmlContent") or ""),
        from_email=sender.email,
        from_name=sender.name,
        reply_to=_text(template.get("replyTo")),
        description=f"Imported from the Brevo template {template_id}.",
        notes=tuple(notes),
        transactional=True,
    )


def _fetch_templates(
    client: BrevoClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.pages("/smtp/templates", "templates", limit=EMAILS_PAGE_SIZE, offset=_offset(checkpoint)):
        emails = [_template_email(template) for template in page.items if template.get("id") is not None]
        yield ImportPage(
            processed=len(page.items),
            save=partial(_save_emails, context, emails, 0),
            checkpoint=_next_checkpoint(page.next_offset),
        )


def _campaign_selected(campaign: Mapping[str, Any], choice: str, now: datetime) -> bool:
    if campaign.get("status") in UNSENT_STATUSES or choice == ALL_CAMPAIGNS:
        return True
    if choice != RECENT_CAMPAIGNS:
        return False
    sent = _timestamp(campaign.get("sentDate"))
    return sent is not None and sent >= now - timedelta(days=RECENT_DAYS)


def _campaign_email(campaign: Mapping[str, Any]) -> _Email:
    campaign_id = campaign.get("id")
    sender = _sender(campaign)
    notes: list[str] = []
    subject = _text(campaign.get("subject"))
    if campaign.get("abTesting") is True:
        subject = _text(campaign.get("subjectA"))
        notes.append("This campaign tests two subjects in Brevo. PostHog imported subject A.")
    status = _text(campaign.get("status")) or "unknown"
    return _Email(
        key=f"brevo-campaign-{campaign_id}",
        label=(_text(campaign.get("name")) or f"Brevo campaign {campaign_id}")[:400],
        subject=subject,
        html=str(campaign.get("htmlContent") or ""),
        from_email=sender.email,
        from_name=sender.name,
        reply_to=_text(campaign.get("replyTo")),
        preview=_text(campaign.get("previewText")),
        description=f"Imported from the Brevo campaign {campaign_id} ({status}).",
        notes=tuple(notes),
    )


def _fetch_campaigns(
    client: BrevoClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    choice = context.settings.get(CAMPAIGNS_SETTING) or UNSENT_CAMPAIGNS
    now = datetime.now(UTC)
    for page in client.pages(
        "/emailCampaigns",
        "campaigns",
        limit=EMAILS_PAGE_SIZE,
        offset=_offset(checkpoint),
        params={"type": "classic"},
    ):
        selected = [
            _campaign_email(campaign)
            for campaign in page.items
            if campaign.get("id") is not None and _campaign_selected(campaign, choice, now)
        ]
        yield ImportPage(
            processed=len(page.items),
            save=partial(_save_emails, context, selected, len(page.items) - len(selected)),
            checkpoint=_next_checkpoint(page.next_offset),
        )


@frozen
class _PendingTemplate:
    position: int
    label: str
    key: str
    fields: dict[str, Any]
    notes: tuple[str, ...]


def _save_emails(context: ImportContext, emails: list[_Email], not_selected: int) -> SavedPage:
    senders = _senders(context.team_id)
    taken = taken_template_keys(context.team_id, [email.key for email in emails])
    items: list[ImportItem] = []
    pending: list[_PendingTemplate] = []
    counts: Counter[str] = Counter({"not_selected": not_selected} if not_selected else {})
    for source in emails:
        if source.key in taken:
            counts["already_present"] += 1
            items.append(
                ImportItem(
                    label=source.label,
                    status="skipped",
                    notes=(
                        f"A template with the key {source.key} is already in PostHog, or was deleted there, so it "
                        "stays as it is.",
                    ),
                )
            )
            continue
        if not source.html.strip():
            counts["no_content"] += 1
            items.append(ImportItem(label=source.label, status="skipped", notes=("This has no content in Brevo.",)))
            continue
        taken.add(source.key)
        # A transactional send carries no person properties, so contact conditions can't decide what it shows.
        converted = convert_email(source.subject, source.html, person_data=not source.transactional)
        preview = convert_text(source.preview, allows_raw=False, person_data=not source.transactional)
        if converted.unconvertible or preview.unconvertible or len(converted.html) > MAX_CONVERTED_HTML_CHARS:
            counts["too_large"] += 1
            items.append(
                ImportItem(
                    label=source.label,
                    status="skipped",
                    notes=("This has too many Brevo tags to import. Rebuild it in PostHog.",),
                )
            )
            continue
        email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
        preview_notes: tuple[str, ...] = ()
        if source.preview:
            # The send puts the preheader into the HTML as it is.
            email["preheader"] = preview.text.replace("<", "&lt;")
            if preview.contact_attributes or preview.params or preview.unsupported:
                preview_notes = ("The preview text uses Brevo tags. Check it with a test send.",)
        if source.reply_to:
            email["replyTo"] = literal_liquid(source.reply_to)
        sender_notes = (
            apply_sender(email, source.from_name, source.from_email, senders)
            if source.from_email
            else ("Brevo has no sender for this email. Choose one before you send it.",)
        )
        notes = (*source.notes, *converted.notes, *preview_notes, *converted.send_notes, *sender_notes)
        fields = {
            "name": source.label,
            "key": source.key,
            "description": " ".join(part for part in (source.description, *notes) if part),
            "type": "email",
            "content": {"templating": "liquid", "email": email},
            # Brevo doesn't say which templates carry reset links or login codes, so every transactional one keeps its
            # sent content out of the message history until someone turns this off.
            "sensitive": source.transactional,
            "tags": [IMPORT_TAG],
        }
        pending.append(
            _PendingTemplate(position=len(items), label=source.label, key=source.key, fields=fields, notes=notes)
        )
        items.append(ImportItem(label=source.label, status="created"))
    if pending:
        # Converting happens before the lock, so a send adding a code email key waits only for the inserts. Under it,
        # a key a send added since the check above wins.
        with transaction.atomic():
            lock_team_keys(context.team_id)
            code_keys = code_email_keys(context.team_id, [entry.key for entry in pending])
            for entry in pending:
                if entry.key in code_keys:
                    counts["already_present"] += 1
                    items[entry.position] = ImportItem(
                        label=entry.label,
                        status="skipped",
                        notes=(f"A code email sends under the key {entry.key}, so this template wasn't imported.",),
                    )
                    continue
                created = create_template(context.team_id, context.created_by_id, entry.fields)
                counts["needs_review" if entry.notes else "created"] += 1
                items[entry.position] = ImportItem(
                    label=entry.label,
                    status="created",
                    url=f"/workflows/library/templates/{created.id}",
                    notes=entry.notes,
                )
    return SavedPage(imported=counts["created"] + counts["needs_review"], counts=dict(counts), items=tuple(items))


def _senders(team_id: int) -> dict[str, IntegrationRecord]:
    return {
        str(sender.config.get("email", "")).lower(): sender
        for sender in IntegrationManager.email.credentials.list(team_id)
    }
