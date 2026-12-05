"""Imports suppressions, unsubscribed contacts, contacts and lists, templates and the domain list from Mailtrap.

The token picks the Mailtrap account. A contact's record holds its custom fields and the lists it's on, so one scan of
the contacts fills every cohort. Mailtrap's API has no automations or campaign content, so nothing here makes a workflow.
Contacts become people only in the contacts step, matched by email.
"""

from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from typing import Any

from django.utils.dateparse import parse_datetime

from posthog.integrations import IntegrationManager, IntegrationRecord

from products.messaging.backend.models.message_preferences import ALL_MESSAGE_PREFERENCE_CATEGORY_ID
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ImportProviderKey
from products.messaging.backend.provider_imports.base import (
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
)
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.provider_imports.mailtrap_templates import convert_template
from products.messaging.backend.services.imported_data import (
    ImportedSuppression,
    code_email_keys,
    import_opt_outs,
    import_suppressions,
)
from products.messaging.backend.services.mailtrap_client import (
    MailtrapAccessDenied,
    MailtrapAPIError,
    MailtrapClient,
    MailtrapRateLimited,
    MailtrapTokenRejected,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH

# The token check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit or retry.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
MISSING_TOKEN_MESSAGE = "Enter your Mailtrap API token. PostHog doesn't keep it between imports."
EXPIRED_TOKEN_MESSAGE = "PostHog deleted the Mailtrap API token when this import ended. Start a new import."
INVALID_TOKEN_MESSAGE = (
    "Mailtrap rejected this API token. Check that you copied all of it, and that it hasn't expired or been deleted."
)
CANNOT_READ_MESSAGE = (
    "This Mailtrap API token can't read {what}. Give it access to the whole account on Mailtrap's API tokens page, "
    "or leave {what} out of this import."
)
LOST_ACCESS_MESSAGE = (
    "Mailtrap stopped accepting this API token during the import. Check it's still active and import again."
)
RATE_LIMITED_MESSAGE = "Mailtrap kept asking PostHog to slow down. Import again later."
IMPORT_TAG = "imported-from-mailtrap"
TEMPLATE_KEY_MAX_LENGTH = 256
# Each list becomes its own cohort, and the contacts step saves them all in one transaction.
MAX_CONTACT_LISTS = 500
TOO_MANY_LISTS_MESSAGE = (
    f"This account has more than {MAX_CONTACT_LISTS} contact lists, more than one contacts import takes. Upload the "
    "lists you need as CSV files instead."
)
# The label PostHog uses for a sender's MAIL FROM subdomain unless the person picks another.
MAIL_FROM_DEFAULT = "feedback"
CONTACT_OPT_OUT_STEPS = ("suppressions", "opt_outs")
# What each step reads, named when the token can't read it. Mailtrap's token permissions are per resource.
_READS: Mapping[str, str] = {
    "suppressions": "suppressions",
    "opt_outs": "contacts",
    "contacts": "contacts",
    "templates": "templates",
    "domains": "sending domains",
}
# Small reads that check access before the run starts. Templates arrive in one large response, so the templates step
# finds out when it runs. A suppressions read counts against a limit of 10 a minute, so its probe asks for one address.
_PROBES: Mapping[str, tuple[str, tuple[tuple[str, str], ...]]] = {
    "suppressions": ("/api/suppressions", (("email", "probe@example.com"),)),
    "opt_outs": ("/api/contacts", ()),
    "contacts": ("/api/contacts", ()),
    "domains": ("/api/domains", ()),
}
_SUPPRESSION_TYPES: Mapping[str, tuple[SuppressionSource, str]] = {
    "hard bounce": (SuppressionSource.BOUNCE, "Imported from Mailtrap (hard bounce)"),
    "spam complaint": (SuppressionSource.COMPLAINT, "Imported from Mailtrap (spam complaint)"),
    "manual import": (SuppressionSource.MANUAL, "Imported from Mailtrap (added by your team)"),
}
_UNSUBSCRIBED = "unsubscription"
_RANK = {SuppressionSource.BOUNCE: 3, SuppressionSource.COMPLAINT: 2, SuppressionSource.MANUAL: 1}


class MailtrapImportProvider(ImportProvider):
    key = ImportProviderKey.MAILTRAP.value
    label = ImportProviderKey.MAILTRAP.label
    retains_credentials = False
    api_key_label = "Mailtrap API token"
    api_key_help = (
        "Create a token with access to the whole account, so it can read your contacts, suppressions, templates and "
        "domains. PostHog only reads from your account, deletes the token as soon as the import ends, and asks for it "
        "again next time."
    )
    api_key_url = "https://mailtrap.io/api-tokens"
    not_imported = (
        "Campaigns, automations, sandbox inboxes, webhooks, send history and stats stay in Mailtrap, because its API "
        "doesn't share them. Rebuild what you need."
    )
    next_steps = (
        "Add each sending domain in PostHog and publish its DNS records. PostHog signs mail with its own keys, so this "
        "needs new records. Leave your Mailtrap records in place while you move.",
        "Open each template with notes and fix what they mention. Mailtrap templates have no sender, so choose one, "
        "then send yourself a test.",
        "Make a template transactional and change your app to send it through PostHog. Pass what you sent as "
        "template_variables as variables. Start with a low-risk email.",
        "If you send a lot of email, move it over several days. Mailbox providers slow down mail from a sender whose "
        "volume jumps.",
        "Once nothing sends through Mailtrap, remove its DNS records and delete the API token you created for this "
        "import.",
    )
    steps = (
        ImportStepSpec(
            key="suppressions",
            label="Suppressions",
            description=(
                "Adds bounced, complained and manually added addresses to your PostHog suppression list, and opts "
                "people who unsubscribed out of all marketing email."
            ),
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("complained", "Spam complaints, which block marketing email only. Mailtrap blocks all email to them."),
                ("manual", "Added by your team, which block marketing email only. Mailtrap blocks all email to them."),
                ("opted_out", "Unsubscribed, now opted out of marketing email"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
                ("unknown_type", "Skipped because PostHog doesn't know why Mailtrap suppressed them"),
            ),
        ),
        ImportStepSpec(
            key="opt_outs",
            label="Unsubscribed contacts",
            description=(
                "Opts contacts who unsubscribed in Mailtrap out of all marketing email, by email address. This works "
                "whether or not you import the contacts as people."
            ),
            count_labels=(
                ("opted_out", "Newly opted out"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
            ),
        ),
        # Needs the opt-out steps in the same run and before it, so no imported contact can be sent marketing email
        # they left in Mailtrap.
        ImportStepSpec(
            key="contacts",
            label="Contacts",
            description=(
                "Matches each contact to a person in PostHog by email and fills in their custom fields where PostHog "
                "has no value. Fills a cohort with all your contacts and one with each list's contacts. Needs "
                "Suppressions and Unsubscribed contacts selected too, so no one who left in Mailtrap gets marketing "
                "email."
            ),
            count_labels=CONTACT_COUNT_LABELS,
            requires=CONTACT_OPT_OUT_STEPS,
            requires_fresh=True,
            needs=CONTACT_OPT_OUT_STEPS,
            counts_as_events=True,
        ),
        new_people_step("Mailtrap"),
        ImportStepSpec(
            key="templates",
            label="Templates",
            description=(
                "Copies each email template into your PostHog library, converted to Liquid, with its Mailtrap ID as "
                "the key. Notes anything to review. Templates you already have here stay as they are."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("no_content", "Skipped because they have no content"),
            ),
        ),
        ImportStepSpec(
            key="domains",
            label="Sending domains",
            description=(
                "Lists your Mailtrap sending domains, their DNS records, and which of them can already send from "
                "PostHog. Domains can't be copied, because PostHog signs mail with its own keys."
            ),
            count_labels=(
                ("ready", "Ready to send from PostHog"),
                ("needs_setup", "Need new DNS records"),
                ("demo", "Mailtrap demo domains, not for PostHog"),
            ),
        ),
    )

    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_TOKEN_MESSAGE)
        if not api_key.isascii():
            raise ImportCredentialsInvalid(INVALID_TOKEN_MESSAGE)
        client = MailtrapClient(
            api_key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0, max_transient_retries=0
        )
        with _translated_errors(INVALID_TOKEN_MESSAGE):
            client.rows("/api/accounts")
        probes = dict.fromkeys((*_PROBES[step], _READS[step]) for step in steps if step in _PROBES)
        for path, params, what in probes:
            with _translated_errors(INVALID_TOKEN_MESSAGE, CANNOT_READ_MESSAGE.format(what=what)):
                client.get(path, dict(params) or None)
        return ImportCredentials(api_key=api_key)

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_TOKEN_MESSAGE)
        client = MailtrapClient(context.api_key)
        # A step the token check already read only loses access while the run goes on.
        checked = step in _PROBES or step not in _READS
        cannot_read = LOST_ACCESS_MESSAGE if checked else CANNOT_READ_MESSAGE.format(what=_READS[step])
        with _translated_errors(LOST_ACCESS_MESSAGE, cannot_read):
            match step:
                case "suppressions":
                    yield from _fetch_suppressions(client, context, checkpoint)
                case "opt_outs":
                    yield from _fetch_opt_outs(client, context, checkpoint)
                case "contacts":
                    yield from _fetch_contacts(client, context)
                case "new_people":
                    yield ImportPage(processed=0, save=new_people_page)
                case "templates":
                    yield from _fetch_templates(client, context)
                case "domains":
                    yield from _fetch_domains(client, context)
                case _:
                    raise UnknownImportStep(f"Mailtrap has no import step named {step}.")


@contextmanager
def _translated_errors(rejected_message: str, denied_message: str | None = None) -> Iterator[None]:
    try:
        yield
    except MailtrapAccessDenied as e:
        raise ImportCredentialsInvalid(denied_message or rejected_message) from e
    except MailtrapTokenRejected as e:
        raise ImportCredentialsInvalid(rejected_message) from e
    except MailtrapRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except MailtrapAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


def _after(checkpoint: StepCheckpoint | None) -> str | None:
    value = checkpoint.get("after") if checkpoint else None
    return str(value) if value else None


def _next_checkpoint(next_after: str | None) -> StepCheckpoint | None:
    return {"after": next_after} if next_after else None


def _fetch_suppressions(
    client: MailtrapClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.suppression_pages(_after(checkpoint)):
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_suppressions, context, page.data),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_suppressions(context: ImportContext, entries: list[dict[str, Any]]) -> SavedPage:
    imported: dict[str, ImportedSuppression] = {}
    unsubscribed: dict[str, list[str]] = {}
    invalid = 0
    unknown = 0
    for entry in entries:
        kind = str(entry.get("type") or "").strip().lower()
        if kind == _UNSUBSCRIBED:
            if email := exact_email(entry.get("email")):
                unsubscribed[email] = [ALL_MESSAGE_PREFERENCE_CATEGORY_ID]
            else:
                invalid += 1
            continue
        email = normalized_email(entry.get("email"))
        origin = _SUPPRESSION_TYPES.get(kind)
        if origin is None:
            unknown += 1
            continue
        if email is None:
            invalid += 1
            continue
        source, reason = origin
        # A hard bounce outranks another entry for the same address, because only a bounce blocks transactional email.
        if email in imported and _RANK[imported[email].source] >= _RANK[source]:
            continue
        imported[email] = ImportedSuppression(
            identifier=email,
            source=source,
            reason=reason,
            suppressed_at=_timestamp(entry.get("created_at")),
            diagnostic=_diagnostic(entry) if source == SuppressionSource.BOUNCE else None,
        )
    result = import_suppressions(context.team_id, imported.values(), context.created_by_id)
    opted_out = import_opt_outs(context.team_id, unsubscribed, context.created_by_id)
    return SavedPage(
        imported=result.total_added + opted_out,
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "complained": result.added.get(SuppressionSource.COMPLAINT, 0),
            "manual": result.added.get(SuppressionSource.MANUAL, 0),
            "opted_out": opted_out,
            "already_present": result.already_present + len(unsubscribed) - opted_out,
            "invalid": invalid,
            "unknown_type": unknown,
        },
    )


def _diagnostic(entry: dict[str, Any]) -> str | None:
    parts = [
        str(entry[name]).strip() for name in ("message_bounce_category", "message_esp_response") if entry.get(name)
    ]
    return " ".join(parts)[:1000] or None


def _timestamp(value: Any) -> datetime | None:
    try:
        return parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _fetch_opt_outs(
    client: MailtrapClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    for page in client.contact_pages(_after(checkpoint), status="unsubscribed"):
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_opt_outs, context, page.data),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_opt_outs(context: ImportContext, contacts: list[dict[str, Any]]) -> SavedPage:
    # The filter asked for unsubscribed contacts, and this checks again in case Mailtrap ignored it.
    unsubscribed = {
        email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID]
        for contact in contacts
        if contact.get("status") == "unsubscribed" and (email := exact_email(contact.get("email")))
    }
    changed = import_opt_outs(context.team_id, unsubscribed, context.created_by_id)
    return SavedPage(
        imported=changed,
        counts={
            "opted_out": changed,
            "already_present": len(unsubscribed) - changed,
            "invalid": sum(1 for contact in contacts if exact_email(contact.get("email")) is None),
        },
    )


def _fetch_contacts(client: MailtrapClient, context: ImportContext) -> Iterator[ImportPage]:
    # Each list's cohort fills in one go, so the step reads every contact before it saves, and a retry reads them again.
    lists = {
        str(row["id"]): str(row.get("name") or row["id"])
        for row in client.rows("/api/contacts/lists")
        if row.get("id") is not None
    }
    if len(lists) > MAX_CONTACT_LISTS:
        raise ImportTooLarge(TOO_MANY_LISTS_MESSAGE)
    contacts = ContactCollector()
    members: dict[str, list[dict[str, str]]] = {list_id: [] for list_id in lists}
    unsubscribed: set[str] = set()
    read = 0
    for page in client.contact_pages():
        read += len(page.data)
        for contact in page.data:
            fields = contact.get("fields")
            row = contacts.add(contact.get("email"), fields if isinstance(fields, dict) else {})
            if row is None:
                continue
            if contact.get("status") == "unsubscribed":
                unsubscribed.add(row["email"].lower())
            list_ids = contact.get("list_ids")
            on_lists = [
                list_id
                for list_id in dict.fromkeys(map(str, list_ids if isinstance(list_ids, list) else []))
                if list_id in members
            ]
            # Each list's cohort holds its own copy of the contact, so the step's limit counts every membership.
            contacts.add_memberships(len(on_lists))
            for list_id in on_lists:
                members[list_id].append(row)
    non_members = frozenset(unsubscribed)
    everyone = ContactList(
        cohort_name="Mailtrap contacts",
        cohort_description="Imported from Mailtrap contacts.",
        source="your Mailtrap contacts",
        rows=contacts.everyone,
        non_members=non_members,
        repeats_merged=contacts.repeats_merged,
        invalid_skipped=contacts.invalid_skipped,
    )
    contact_lists = [
        ContactList(
            cohort_name=f"{name[:MAX_SOURCE_NAME_LENGTH]} (from Mailtrap)",
            cohort_description=f"Imported from Mailtrap contact list {list_id}.",
            source=f'the Mailtrap list "{name}"',
            rows=tuple({id(row): row for row in members[list_id]}.values()),
            non_members=non_members,
        )
        for list_id, name in sorted(lists.items(), key=lambda item: item[1].lower())
    ]
    yield ImportPage(
        processed=read,
        save=partial(save_contact_lists, context, everyone, contact_lists, contacts.other_spellings),
    )


def _fetch_templates(client: MailtrapClient, context: ImportContext) -> Iterator[ImportPage]:
    # Mailtrap answers with every template, content included, in one response.
    templates = client.rows("/api/email_templates")
    yield ImportPage(processed=len(templates), save=partial(_save_templates, context, templates))


def _template_key(template: Mapping[str, Any]) -> str:
    uuid = str(template.get("uuid") or "").strip()
    # The app sends a Mailtrap template by its UUID, so the same key needs the fewest changes in the app.
    if uuid and len(uuid) <= TEMPLATE_KEY_MAX_LENGTH and all(char.isalnum() or char in "-_" for char in uuid):
        return uuid
    return f"mailtrap-{template.get('id')}"


def _save_templates(context: ImportContext, templates: list[dict[str, Any]]) -> SavedPage:
    keys = [_template_key(template) for template in templates]
    code_keys = code_email_keys(context.team_id, keys)
    taken = code_keys | set(
        MessageTemplate.objects.filter(team_id=context.team_id, key__in=keys).values_list("key", flat=True)
    )
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for template, key in zip(templates, keys):
        name = str(template.get("name") or key).strip()[:400] or key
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
        converted = convert_template(template)
        if not converted.has_content:
            counts["no_content"] += 1
            items.append(ImportItem(label=name, status="skipped", notes=("This template has no content in Mailtrap.",)))
            continue
        taken.add(key)
        email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
        if converted.text:
            email["text"] = converted.text
        notes = converted.notes
        category = str(template.get("category") or "").strip()
        description = ["Imported from Mailtrap."]
        if category:
            description.append(f"Mailtrap category: {category[:200]}.")
        created = create_template(
            context.team_id,
            context.created_by_id,
            {
                "name": name,
                "key": key,
                "description": " ".join((*description, *notes)),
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


def _fetch_domains(client: MailtrapClient, context: ImportContext) -> Iterator[ImportPage]:
    domains = client.rows("/api/domains")
    yield ImportPage(processed=len(domains), save=partial(_save_domains, context, domains))


def _senders_by_domain(team_id: int) -> dict[str, list[IntegrationRecord]]:
    senders_by_domain: dict[str, list[IntegrationRecord]] = {}
    for sender in IntegrationManager.email.credentials.list(team_id):
        senders_by_domain.setdefault(str(sender.config.get("domain", "")).lower(), []).append(sender)
    return senders_by_domain


def _save_domains(context: ImportContext, domains: list[dict[str, Any]]) -> SavedPage:
    senders_by_domain = _senders_by_domain(context.team_id)
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for domain in sorted(domains, key=lambda row: str(row.get("domain_name") or "").lower()):
        name = str(domain.get("domain_name") or "").strip().lower()
        if not name:
            continue
        senders = senders_by_domain.get(name, [])
        url = f"/workflows/channels/email/{senders[0].id}" if senders else "/workflows/channels"
        if domain.get("demo") is True or domain.get("compliance_status") in ("demo", "demo_exhausted"):
            counts["demo"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="listed",
                    url=url,
                    notes=("This is a Mailtrap demo domain. It can't send from PostHog.",),
                )
            )
            continue
        ready = any(sender.config.get("verified") for sender in senders)
        notes: list[str] = []
        if not ready:
            notes.append(
                "Waiting for DNS. Check the records on this domain's page."
                if senders
                else "Add this domain in PostHog to get its DNS records."
            )
        notes.extend(_mailtrap_notes(domain))
        counts["ready" if ready else "needs_setup"] += 1
        items.append(ImportItem(label=name, status="listed", url=url, notes=tuple(notes)))
    return SavedPage(imported=0, counts=dict(counts), items=tuple(items))


def _mailtrap_notes(domain: Mapping[str, Any]) -> list[str]:
    notes: list[str] = []
    records = [record for record in domain.get("dns_records") or [] if isinstance(record, dict)]
    if records:
        shown = ", ".join(
            f"{str(record.get('type') or '?').upper()} {record.get('name') or record.get('domain') or ''}".strip()
            for record in records[:6]
        )
        more = f" and {len(records) - 6} more" if len(records) > 6 else ""
        notes.append(
            f"Mailtrap's records here: {shown}{more}. Keep them until nothing sends through Mailtrap, then remove them."
        )
    if domain.get("dns_verified") is not True:
        notes.append("Mailtrap hasn't verified this domain's DNS records.")
    if any(_first_label(record) == MAIL_FROM_DEFAULT for record in records):
        notes.append(
            f"Mailtrap already uses the {MAIL_FROM_DEFAULT} subdomain here. Choose a different MAIL FROM subdomain in "
            "PostHog, or both tools will share one record and one of them will break."
        )
    if domain.get("auto_unsubscribe_link_enabled") is True:
        notes.append(
            "Mailtrap adds an unsubscribe link to email from this domain, and PostHog doesn't. Add one to marketing "
            "templates."
        )
    return notes


def _first_label(record: Mapping[str, Any]) -> str:
    name = str(record.get("name") or "").strip().lower()
    domain = str(record.get("domain") or "").strip().lower()
    # Mailtrap may give a record's name relative to the domain or in full.
    if domain and name == domain:
        return ""
    if domain and name.endswith(f".{domain}"):
        name = name[: -len(domain) - 1]
    return name.split(".")[0]
