"""Imports suppressions, unsubscribed contacts, contacts and lists, templates and the domain list from Mailtrap.

The token picks the Mailtrap account. A contact's record holds its custom fields and the lists it's on, so one scan of
the contacts fills every cohort. Mailtrap's API has no automations or campaign content, so nothing here makes a workflow.
Contacts become people only in the contacts step, matched by email.
"""

import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import field, replace
from datetime import datetime
from functools import partial
from typing import Any, Literal

from django.db import transaction
from django.db.models import QuerySet
from django.db.models.functions import Lower
from django.utils.dateparse import parse_datetime

from posthog.dataclasses import frozen
from posthog.token_bucket import BucketDecision, Budget, consume

from products.messaging.backend.models.message_preferences import (
    ALL_MESSAGE_PREFERENCE_CATEGORY_ID,
    MessageRecipientPreference,
    PreferenceStatus,
)
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.provider_import_run import ImportProviderKey
from products.messaging.backend.models.transactional_email_key import lock_team_keys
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
from products.messaging.backend.provider_imports.mailtrap_templates import ConvertedTemplate, convert_template
from products.messaging.backend.services import imported_data
from products.messaging.backend.services.imported_data import (
    ImportedSuppression,
    code_email_keys,
    import_opt_outs_changed,
    import_suppressions,
)
from products.messaging.backend.services.mailtrap_client import (
    MailtrapAccessDenied,
    MailtrapAPIError,
    MailtrapClient,
    MailtrapRateLimited,
    MailtrapResponseTooLarge,
    MailtrapSeveralAccounts,
    MailtrapTokenRejected,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH

# The token check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit or retry.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
# Each token check calls Mailtrap from a web request before any run exists, and a made-up token gets a budget of its
# own, so the project's checks share this budget.
TOKEN_CHECK_BUDGET = Budget(burst=10, per_hour=60)
TOO_MANY_CHECKS_MESSAGE = "This project checked too many Mailtrap API tokens. Wait a few minutes and import again."
MISSING_TOKEN_MESSAGE = "Enter your Mailtrap API token. PostHog doesn't keep it between imports."
EXPIRED_TOKEN_MESSAGE = "PostHog deleted the Mailtrap API token when this import ended. Start a new import."
INVALID_TOKEN_MESSAGE = (
    "Mailtrap rejected this API token. Check that you copied all of it, and that it hasn't expired or been deleted."
)
CANNOT_READ_MESSAGE = (
    "This Mailtrap API token can't read {what}. Give it viewer access to {what} on Mailtrap's API tokens page, or "
    "leave {what} out of this import."
)
LOST_ACCESS_MESSAGE = (
    "Mailtrap stopped accepting this API token during the import. Check it's still active and import again."
)
RATE_LIMITED_MESSAGE = "Mailtrap kept asking PostHog to slow down. Import again later."
IMPORT_TAG = "imported-from-mailtrap"
TEMPLATE_KEY_MAX_LENGTH = 256
# Each batch of templates is converted and saved before the next is converted, so the converted copies of a large
# library never sit in memory at once.
TEMPLATE_BATCH_SIZE = 20
TEMPLATE_BATCH_CHARS = 2_000_000
# Each list becomes its own cohort, and the contacts step saves them all in one transaction.
MAX_CONTACT_LISTS = 500
TOO_MANY_LISTS_MESSAGE = (
    f"This account has more than {MAX_CONTACT_LISTS} contact lists, more than one contacts import takes. Upload the "
    "lists you need as CSV files instead."
)
SUPPRESSION_BATCH_SIZE = 1000
MAX_SUPPRESSION_ENTRIES = 500_000
# The whole list stays in memory until it's saved, so one large account can't fill the worker's memory.
MAX_SUPPRESSION_BYTES = 200 * 1024 * 1024
# What one kept address holds besides its strings, rounded up: its entry, its record, its timestamp and an empty set.
SUPPRESSION_ENTRY_OVERHEAD_BYTES = 512
# Unsubscribed contacts one opt-outs run reads, so a cursor that never ends can't page forever.
MAX_OPT_OUT_CONTACTS = 500_000
# Contacts the contacts step reads, invalid ones included, for the same reason.
MAX_SCANNED_CONTACTS = 500_000
TOO_MANY_SCANNED_CONTACTS_MESSAGE = (
    "This Mailtrap account has more contacts than one import reads. Upload your people as a CSV file instead."
)
TOO_MANY_SUPPRESSIONS_MESSAGE = (
    "This Mailtrap account has more suppressions than PostHog can import at once. Contact support to import it."
)
TOO_LARGE_RESPONSE_MESSAGE = (
    "Mailtrap sent more data in one response than PostHog can import at once, such as a very large template library. "
    "Contact support to import it."
)
TOO_MANY_OPT_OUTS_MESSAGE = "This Mailtrap account has more unsubscribed contacts than PostHog can import at once. Contact support to import it."
# The label PostHog uses for a sender's MAIL FROM subdomain unless the person picks another.
MAIL_FROM_DEFAULT = "feedback"
CONTACT_OPT_OUT_STEPS = ("suppressions", "opt_outs")
# What each step reads, named when the token can't read it. Mailtrap's token permissions are per resource.
_READS: Mapping[str, str] = {
    "suppressions": "suppressions",
    "opt_outs": "contacts and suppressions",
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
# Mailtrap blocks transactional email to an address suppressed on these sending streams, so PostHog does too.
_TRANSACTIONAL_STREAMS = frozenset({"transactional", "any"})
_TRANSACTIONAL_UNSUBSCRIBE = (
    SuppressionSource.MANUAL,
    "Imported from Mailtrap (unsubscribed from transactional email)",
)
_CODE_EMAIL_NOTE = "Your app already sends email under the key {key}, so this template wasn't imported."
# A complaint wins over a bounce for the same address, so removing it still asks for confirmation. The bounce still
# blocks transactional email, through `blocks_transactional`.
_RANK = {SuppressionSource.COMPLAINT: 3, SuppressionSource.BOUNCE: 2, SuppressionSource.MANUAL: 1}


class MailtrapImportProvider(ImportProvider):
    key = ImportProviderKey.MAILTRAP.value
    label = ImportProviderKey.MAILTRAP.label
    retains_credentials = False
    api_key_label = "Mailtrap API token"
    api_key_help = (
        "Create a token just for this import, with viewer access to only what the steps you pick read: contacts, "
        "suppressions, templates or sending domains. PostHog only reads from your account, deletes the token as soon "
        "as the import ends, and asks for it again next time. Delete it in Mailtrap once you're done importing."
    )
    api_key_url = "https://mailtrap.io/api-tokens"
    not_imported = (
        "Campaigns, automations, sandbox inboxes, webhooks, send history and stats stay in Mailtrap, because its API "
        "doesn't share them. Rebuild what you need. Tracking opt-outs stay too, because PostHog can't turn off open "
        "and click tracking for one person. Opt-outs from a single subscription topic stay in Mailtrap, because its "
        "API doesn't share them. Re-create them in PostHog before you send marketing email."
    )
    next_steps = (
        "Add each sending domain in PostHog and publish its DNS records. PostHog signs mail with its own keys, so this "
        "needs new records. Leave your Mailtrap records in place while you move.",
        "Open each template with notes and fix what they mention. Mailtrap templates have no sender, so choose one, "
        "then send yourself a test.",
        "Wait 5 minutes after the import finishes before you send email through PostHog. Imported blocks and "
        "unsubscribes take up to 5 minutes to reach every server that sends email.",
        "Make a template transactional and change your app to send it through PostHog. Pass what you sent as "
        "template_variables as variables. Start with a low-risk email.",
        "If you send a lot of email, move it over several days. Mailbox providers slow down mail from a sender whose "
        "volume jumps.",
        "Once nothing sends through Mailtrap, remove the DNS records only Mailtrap uses, keep your DMARC record, and "
        "delete the API token you created for this import.",
    )
    steps = (
        ImportStepSpec(
            key="suppressions",
            label="Suppressions",
            description=(
                "Adds bounced, complained and manually added addresses to your PostHog suppression list, and opts "
                "people who unsubscribed out of all marketing email. An address Mailtrap blocks from transactional "
                "email stays blocked from it in PostHog. PostHog has no per-domain blocks, so one Mailtrap applied to "
                "one sending domain applies to every sender."
            ),
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("complained", "Spam complaints, which block marketing email, and transactional email if Mailtrap did"),
                (
                    "manual",
                    "Added by your team or unsubscribed from transactional email, which block marketing email, and "
                    "transactional email if Mailtrap did",
                ),
                ("opted_out", "Unsubscribed, now opted out of marketing email"),
                ("kept_opted_in", "Unsubscribed, but opted in to all email in PostHog, left opted in"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
                ("unknown_type", "Skipped because PostHog doesn't know why Mailtrap suppressed them"),
                ("widened", "Applied to one sending domain in Mailtrap, now to every sender"),
            ),
        ),
        ImportStepSpec(
            key="opt_outs",
            label="Unsubscribed contacts",
            description=(
                "Opts contacts who unsubscribed in Mailtrap out of all marketing email, by email address. This works "
                "whether or not you import the contacts as people. Contacts Mailtrap suppressed for another reason, "
                "such as a bounce, are left to Suppressions."
            ),
            count_labels=(
                ("opted_out", "Newly opted out"),
                ("kept_opted_in", "Opted in to all email in PostHog, left opted in. Check them before you send"),
                (
                    "suppressed",
                    "Suppressed in Mailtrap for another reason, such as a bounce, which Suppressions imports",
                ),
                ("unexplained", "Unsubscribed in Mailtrap for a reason PostHog couldn't check, left as they are"),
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
                ("unconverted", "Skipped because a condition, a loop or the whole template couldn't convert"),
            ),
        ),
        ImportStepSpec(
            key="domains",
            label="Sending domains",
            description=(
                "Lists your Mailtrap sending domains and their DNS records. Domains can't be copied, because "
                "PostHog signs mail with its own keys."
            ),
            count_labels=(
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
        decision = consume(f"messaging_import:mailtrap_token_check:{team_id}", TOKEN_CHECK_BUDGET)
        # A Redis outage lets the check through, and the egress budget still bounds the calls to Mailtrap.
        if isinstance(decision, BucketDecision) and not decision.allowed:
            raise ImportProviderUnavailable(TOO_MANY_CHECKS_MESSAGE)
        client = MailtrapClient(
            api_key,
            timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS,
            max_rate_limit_waits=0,
            max_transient_retries=0,
            token_check=True,
        )
        with _translated_errors(INVALID_TOKEN_MESSAGE):
            client.account_id()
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
                    yield from _fetch_templates(client, context, checkpoint)
                case "domains":
                    yield from _fetch_domains(client)
                case _:
                    raise UnknownImportStep(f"Mailtrap has no import step named {step}.")


@contextmanager
def _translated_errors(rejected_message: str, denied_message: str | None = None) -> Iterator[None]:
    try:
        yield
    except MailtrapSeveralAccounts as e:
        raise ImportCredentialsInvalid(str(e)) from e
    except MailtrapResponseTooLarge as e:
        raise ImportTooLarge(TOO_LARGE_RESPONSE_MESSAGE) from e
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


@frozen(frozen=False)
class _SuppressedAddress:
    suppression: ImportedSuppression | None = None
    unsubscribed: set[str] = field(default_factory=set)
    blocks_transactional: bool = False
    # Entries Mailtrap applied to one sending domain, which apply to every sender in PostHog.
    widened: int = 0


@frozen
class _SuppressionList:
    by_address: dict[str, _SuppressedAddress]
    invalid: int
    unknown: int
    # Entries Mailtrap applied to one sending domain. PostHog has no per-domain blocks, so they apply to every sender.
    widened: int


def _read_suppressions(client: MailtrapClient, only: frozenset[str] | None = None) -> _SuppressionList:
    """Mailtrap's suppression list, or only its entries for the addresses in ``only``, lowercased."""
    # An address can be on more than one page, and only a hard bounce blocks transactional email, so the step reads
    # the whole list before it saves any of it.
    by_address: dict[str, _SuppressedAddress] = {}
    read = invalid = unknown = widened = held_bytes = 0
    for page in client.suppression_pages():
        read += len(page.data)
        entries = page.data if only is None else [e for e in page.data if normalized_email(e.get("email")) in only]
        held_bytes += sum(map(_held_bytes, entries))
        if read > MAX_SUPPRESSION_ENTRIES or held_bytes > MAX_SUPPRESSION_BYTES:
            raise ImportTooLarge(TOO_MANY_SUPPRESSIONS_MESSAGE)
        for entry in entries:
            outcome = _add_suppression(by_address, entry)
            invalid += outcome == "invalid"
            unknown += outcome == "unknown"
            if outcome == "added" and entry.get("domain_name"):
                widened += 1
                by_address[str(normalized_email(entry.get("email")))].widened += 1
    return _SuppressionList(by_address=by_address, invalid=invalid, unknown=unknown, widened=widened)


def _widened_warnings(widened: int) -> tuple[str, ...]:
    if not widened:
        return ()
    blocks = "block" if widened == 1 else "blocks"
    return (
        f"{widened:,} {blocks} Mailtrap applied to one sending domain now apply to every sender in PostHog, which has "
        "no per-domain blocks.",
    )


def _held_bytes(entry: dict[str, Any]) -> int:
    """The memory an entry's address keeps until the list is saved, counted as Python stores it, so an address with
    accents or emoji counts more than its characters."""
    email = str(entry.get("email") or "")
    return sys.getsizeof(email) + sys.getsizeof(_diagnostic(entry) or "") + SUPPRESSION_ENTRY_OVERHEAD_BYTES


def _add_suppression(
    by_address: dict[str, _SuppressedAddress], entry: dict[str, Any]
) -> Literal["added", "invalid", "unknown"]:
    kind = str(entry.get("type") or "").strip().lower()
    origin = _SUPPRESSION_TYPES.get(kind)
    if kind != _UNSUBSCRIBED and origin is None:
        return "unknown"
    email = normalized_email(entry.get("email"))
    if email is None:
        return "invalid"
    suppressed = by_address.setdefault(email, _SuppressedAddress())
    stream = str(entry.get("sending_stream") or "").strip().lower()
    blocks_transactional = stream in _TRANSACTIONAL_STREAMS or (
        origin is not None and origin[0] == SuppressionSource.BOUNCE
    )
    suppressed.blocks_transactional |= blocks_transactional
    if origin is None:
        if exact := exact_email(entry.get("email")):
            suppressed.unsubscribed.add(exact)
        if not blocks_transactional:
            return "added"
        # An opt-out only stops marketing email, so a transactional unsubscribe also needs a suppression.
        origin = _TRANSACTIONAL_UNSUBSCRIBE
    source, reason = origin
    current = suppressed.suppression
    if current is None or _RANK[source] > _RANK[current.source]:
        suppressed.suppression = ImportedSuppression(
            identifier=email,
            source=source,
            reason=reason,
            suppressed_at=_timestamp(entry.get("created_at")),
            diagnostic=_diagnostic(entry) if source == SuppressionSource.BOUNCE else None,
        )
    return "added"


def _fetch_suppressions(
    client: MailtrapClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    suppressions = _read_suppressions(client)
    padded = _padded_opt_ins(context.team_id)
    after = str(checkpoint.get("after_address") or "") if checkpoint else ""
    if after:
        yield from _replayed_suppressions(context, padded, suppressions, after)
    addresses = sorted(address for address in suppressions.by_address if address > after)
    skipped = (suppressions.invalid, suppressions.unknown) if checkpoint is None else (0, 0)
    widened = suppressions.widened if checkpoint is None else 0
    starts = range(0, len(addresses), SUPPRESSION_BATCH_SIZE) or range(1)
    for start in starts:
        batch = addresses[start : start + SUPPRESSION_BATCH_SIZE]
        batch_skipped = skipped if start == 0 else (0, 0)
        yield ImportPage(
            processed=len(batch) + sum(batch_skipped),
            save=partial(
                _save_suppressions,
                context,
                padded,
                [suppressions.by_address[address] for address in batch],
                *batch_skipped,
                widened=widened if start == 0 else 0,
            ),
            checkpoint=None if start + SUPPRESSION_BATCH_SIZE >= len(addresses) else {"after_address": batch[-1]},
        )


def _replayed_suppressions(
    context: ImportContext, padded: frozenset[str], suppressions: _SuppressionList, after: str
) -> Iterator[ImportPage]:
    # Mailtrap's list can change between attempts, such as a new complaint for an address before the checkpoint, so a
    # retry saves those addresses again. Saving adds only what's missing, and these pages count only what they add.
    saved = sorted(address for address in suppressions.by_address if address <= after)
    for start in range(0, len(saved), SUPPRESSION_BATCH_SIZE):
        entries = [suppressions.by_address[address] for address in saved[start : start + SUPPRESSION_BATCH_SIZE]]
        yield ImportPage(
            processed=0,
            save=partial(_save_suppressions, context, padded, entries, 0, 0, replayed=True),
            checkpoint={"after_address": after},
        )


def _save_suppressions(
    context: ImportContext,
    padded: frozenset[str],
    entries: list[_SuppressedAddress],
    invalid: int,
    unknown: int,
    *,
    replayed: bool = False,
    widened: int = 0,
) -> SavedPage:
    unsubscribed = {email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for entry in entries for email in entry.unsubscribed}
    suppressions = [
        replace(entry.suppression, blocks_transactional=entry.blocks_transactional)
        for entry in entries
        if entry.suppression
    ]
    result = import_suppressions(context.team_id, suppressions, context.created_by_id)
    changed = import_opt_outs_changed(context.team_id, unsubscribed, context.created_by_id)
    opted_in = _opted_in(context.team_id, unsubscribed, padded)
    opted_out = len(changed)
    return SavedPage(
        imported=result.total_added + opted_out,
        warnings=(*_opted_in_warnings(len(opted_in)), *_widened_warnings(widened)),
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "complained": result.added.get(SuppressionSource.COMPLAINT, 0),
            "manual": result.added.get(SuppressionSource.MANUAL, 0),
            "opted_out": opted_out,
            "kept_opted_in": len(opted_in),
            "already_present": 0
            if replayed
            else result.already_present + len(unsubscribed.keys() - changed - opted_in),
            "invalid": invalid,
            "unknown_type": unknown,
            "widened": widened,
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
    read = 0
    padded = _padded_opt_ins(context.team_id)
    unsubscribes = _unsubscribe_addresses(client)
    refreshed: _SuppressionList | None = None
    for page in client.contact_pages(_after(checkpoint), status="unsubscribed"):
        read += len(page.data)
        if read > MAX_OPT_OUT_CONTACTS:
            raise ImportTooLarge(TOO_MANY_OPT_OUTS_MESSAGE)
        missing = {
            address
            for contact in page.data
            if contact.get("status") == "unsubscribed"
            and (address := normalized_email(contact.get("email")))
            and address not in unsubscribes
        }
        if missing and refreshed is None:
            # Someone can leave Mailtrap after the step read the list, and a contact's status doesn't say why, so the
            # step reads the list again, once.
            refreshed = _read_suppressions(client)
            unsubscribes = frozenset(address for address, entry in refreshed.by_address.items() if entry.unsubscribed)
        late = [refreshed.by_address[address] for address in missing if refreshed and address in refreshed.by_address]
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_opt_outs_page, context, padded, unsubscribes, page.data, late, len(missing) - len(late)),
            checkpoint=_next_checkpoint(page.next_after),
        )


def _save_opt_outs_page(
    context: ImportContext,
    padded: frozenset[str],
    unsubscribes: frozenset[str],
    contacts: list[dict[str, Any]],
    late: list[_SuppressedAddress],
    unexplained: int,
) -> SavedPage:
    saved = _save_opt_outs(context, padded, unsubscribes, contacts)
    if late and "suppressions" in context.steps:
        widened = sum(entry.widened for entry in late)
        saved = _merged(saved, _save_suppressions(context, padded, late, 0, 0, widened=widened))
    if not unexplained:
        return saved
    contacts_word = "contact" if unexplained == 1 else "contacts"
    warning = (
        f"{unexplained:,} {contacts_word} are unsubscribed in Mailtrap, but PostHog couldn't check why on Mailtrap's "
        "suppression list, so they weren't opted out. Import again to check them."
    )
    return replace(
        saved,
        warnings=(*saved.warnings, warning),
        counts={
            **saved.counts,
            "suppressed": saved.counts.get("suppressed", 0) - unexplained,
            "unexplained": unexplained,
        },
    )


def _merged(first: SavedPage, second: SavedPage) -> SavedPage:
    if first.error is not None:
        return first
    counts = Counter(first.counts)
    counts.update(second.counts)
    return replace(
        first,
        imported=first.imported + second.imported,
        counts=dict(counts),
        warnings=(*first.warnings, *second.warnings),
    )


def _unsubscribe_addresses(client: MailtrapClient) -> frozenset[str]:
    """The addresses Mailtrap suppresses because the person unsubscribed. A contact's status is "unsubscribed" for any
    address on the suppression list, a bounce or complaint included, so only these become opt-outs:
    https://docs.mailtrap.io/api-docs/email-marketing/contacts/contacts/get-a-list-of-contacts"""
    addresses: set[str] = set()
    read = 0
    for page in client.suppression_pages():
        read += len(page.data)
        if read > MAX_SUPPRESSION_ENTRIES:
            raise ImportTooLarge(TOO_MANY_SUPPRESSIONS_MESSAGE)
        addresses.update(
            address
            for entry in page.data
            if str(entry.get("type") or "").strip().lower() == _UNSUBSCRIBED
            and (address := normalized_email(entry.get("email")))
        )
    return frozenset(addresses)


def _save_opt_outs(
    context: ImportContext, padded: frozenset[str], unsubscribes: frozenset[str], contacts: list[dict[str, Any]]
) -> SavedPage:
    # The filter asked for unsubscribed contacts, and this checks again in case Mailtrap ignored it.
    suppressed = {
        email
        for contact in contacts
        if contact.get("status") == "unsubscribed" and (email := exact_email(contact.get("email")))
    }
    unsubscribed = {
        email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for email in suppressed if normalized_email(email) in unsubscribes
    }
    changed = import_opt_outs_changed(context.team_id, unsubscribed, context.created_by_id)
    opted_in = _opted_in(context.team_id, unsubscribed, padded)
    return SavedPage(
        imported=len(changed),
        counts={
            "opted_out": len(changed),
            "kept_opted_in": len(opted_in),
            "already_present": len(unsubscribed.keys() - changed - opted_in),
            "suppressed": len(suppressed) - len(unsubscribed),
            "invalid": sum(1 for contact in contacts if exact_email(contact.get("email")) is None),
        },
        warnings=_opted_in_warnings(len(opted_in)),
    )


def _opted_in(team_id: int, emails: Iterable[str], padded: frozenset[str]) -> set[str]:
    """Which of these addresses opted in to all email in PostHog, which an imported opt-out leaves as it is. A person
    can have opted in under other capitals, so the match ignores them. ``padded`` holds the opt-ins stored with spaces
    around them, from `_padded_opt_ins`, which this lookup's index can't find."""
    by_normalized = {normalized: email for email in emails if (normalized := normalized_email(email))}
    matched = (
        _opted_in_preferences(team_id)
        .annotate(normalized=Lower("identifier"))
        .filter(normalized__in=list(by_normalized))
        .values_list("normalized", flat=True)
    )
    return {by_normalized[normalized] for normalized in {*matched, *(padded & by_normalized.keys())}}


# Any address that starts or ends with something other than a letter or digit. Postgres's idea of whitespace differs
# from Python's, which `normalized_email` strips, so this is wider than either and Python decides.
_PADDED = r"^[^[:alnum:]]|[^[:alnum:]]$"


def _padded_opt_ins(team_id: int) -> frozenset[str]:
    """The team's opt-ins to all email stored with whitespace around the address, such as a tab or a no-break space,
    normalized. Usually none, and a step reads them once rather than on every page."""
    identifiers = _opted_in_preferences(team_id).filter(identifier__regex=_PADDED).values_list("identifier", flat=True)
    return frozenset(
        normalized
        for identifier in identifiers
        if (normalized := normalized_email(identifier)) and normalized != identifier.lower()
    )


def _opted_in_preferences(team_id: int) -> QuerySet[MessageRecipientPreference]:
    return MessageRecipientPreference.objects.filter(
        team_id=team_id, **{f"preferences__{ALL_MESSAGE_PREFERENCE_CATEGORY_ID}": PreferenceStatus.OPTED_IN}
    )


def _opted_in_warnings(opted_in: int) -> tuple[str, ...]:
    if not opted_in:
        return ()
    people = "person" if opted_in == 1 else "people"
    return (
        f"{opted_in:,} {people} unsubscribed in Mailtrap but opted in to all email in PostHog, so PostHog still sends "
        "them marketing email. Check them on the Opt-outs page before you send.",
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
    # A list's cohort only needs each member's address, because the everyone list sends their fields.
    addresses: dict[str, dict[str, str]] = {}
    # Suppressed in Mailtrap for any reason. They stay out of every cohort.
    unsubscribed: set[str] = set()
    read = 0
    for page in client.contact_pages():
        read += len(page.data)
        if read > MAX_SCANNED_CONTACTS:
            raise ImportTooLarge(TOO_MANY_SCANNED_CONTACTS_MESSAGE)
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
            address = addresses.setdefault(row["email"].lower(), {"email": row["email"]})
            for list_id in on_lists:
                members[list_id].append(address)
    non_members = frozenset(unsubscribed)
    account = f"account {client.account_id()}"
    everyone = ContactList(
        cohort_name="Mailtrap contacts",
        cohort_description=f"Imported from Mailtrap contacts of {account}.",
        source="your Mailtrap contacts",
        rows=contacts.everyone,
        non_members=non_members,
        repeats_merged=contacts.repeats_merged,
        invalid_skipped=contacts.invalid_skipped,
    )
    contact_lists = [
        ContactList(
            cohort_name=f"{name[:MAX_SOURCE_NAME_LENGTH]} (from Mailtrap)",
            cohort_description=f"Imported from Mailtrap contact list {list_id} of {account}.",
            source=f'the Mailtrap list "{name}"',
            rows=tuple({id(row): row for row in members[list_id]}.values()),
            non_members=non_members,
        )
        for list_id, name in sorted(lists.items(), key=lambda item: item[1].lower())
    ]
    # Someone can leave Mailtrap after the opt-out steps ran, and a contact's status doesn't say why, so the step reads
    # the suppressed contacts' entries and saves them the way the suppressions step does.
    suppressed = _read_suppressions(client, only=non_members)
    padded = _padded_opt_ins(context.team_id)
    yield ImportPage(
        processed=read,
        save=partial(_save_contacts, context, everyone, contact_lists, contacts.other_spellings, padded, suppressed),
    )


def _save_contacts(
    context: ImportContext,
    everyone: ContactList,
    lists: list[ContactList],
    other_spellings: Sequence[str],
    padded: frozenset[str],
    suppressed: _SuppressionList,
) -> SavedPage:
    saved = save_contact_lists(context, everyone, lists, other_spellings)
    entries = list(suppressed.by_address.values())
    # Up to every contact can be suppressed, so the entries save in parts that each fit in one query.
    size = imported_data.LOOKUP_CHUNK_SIZE
    for start in range(0, len(entries), size):
        batch = entries[start : start + size]
        widened = sum(entry.widened for entry in batch)
        saved = _merged(saved, _save_suppressions(context, padded, batch, 0, 0, widened=widened))
    return saved


def _fetch_templates(
    client: MailtrapClient, context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    after = int(checkpoint["after_id"]) if checkpoint and "after_id" in checkpoint else None
    # Mailtrap answers with every template, content included, in one response. Sorted by ID, so a retry continues
    # after the last saved batch whatever order Mailtrap sends them in.
    templates = sorted(
        (
            template
            for template in client.rows("/api/email_templates")
            if after is None or _template_id(template) > after
        ),
        key=_template_id,
    )
    batches = list(_template_batches(templates))
    for index, batch in enumerate(batches):
        last = index == len(batches) - 1
        yield ImportPage(
            processed=len(batch),
            save=partial(_save_templates, context, batch),
            checkpoint=None if last else {"after_id": _template_id(batch[-1])},
        )


def _template_id(template: Mapping[str, Any]) -> int:
    value = template.get("id")
    return value if isinstance(value, int) else -1


def _template_batches(templates: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    chars = 0
    for template in templates:
        size = sum(len(value) for value in template.values() if isinstance(value, str))
        if batch and (len(batch) >= TEMPLATE_BATCH_SIZE or chars + size > TEMPLATE_BATCH_CHARS):
            yield batch
            batch, chars = [], 0
        batch.append(template)
        chars += size
    # The last batch, or an empty one for an account with no templates, so the step still saves its counts.
    yield batch


def _template_key(template: Mapping[str, Any]) -> str:
    uuid = str(template.get("uuid") or "").strip()
    # The app sends a Mailtrap template by its UUID, so the same key needs the fewest changes in the app.
    if uuid and len(uuid) <= TEMPLATE_KEY_MAX_LENGTH and all(char.isalnum() or char in "-_" for char in uuid):
        return uuid
    return f"mailtrap-{template.get('id')}"


@frozen
class _PendingTemplate:
    position: int
    label: str
    key: str
    fields: dict[str, Any]
    notes: tuple[str, ...]


def _save_templates(context: ImportContext, templates: list[dict[str, Any]]) -> SavedPage:
    keys = [_template_key(template) for template in templates]
    code_keys = code_email_keys(context.team_id, keys)
    taken = code_keys | set(
        MessageTemplate.objects.filter(team_id=context.team_id, key__in=keys).values_list("key", flat=True)
    )
    items: list[ImportItem] = []
    pending: list[_PendingTemplate] = []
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
                        _CODE_EMAIL_NOTE.format(key=key)
                        if key in code_keys
                        else f"A template with the key {key} is already in PostHog, or was deleted there, so it stays as it is.",
                    ),
                )
            )
            continue
        converted = convert_template(template)
        if skipped := _skipped(converted):
            counts[skipped.count] += 1
            items.append(ImportItem(label=name, status="skipped", notes=(skipped.note,)))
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
        fields = {
            "name": name,
            "key": key,
            "description": " ".join((*description, *notes)),
            "type": "email",
            "content": {"templating": "liquid", "email": email},
            # Mailtrap templates are sent from an app, and nothing says which carry reset links or login codes, so
            # each keeps its sent content out of the message history until someone turns this off.
            "sensitive": True,
            "tags": [IMPORT_TAG],
        }
        pending.append(_PendingTemplate(position=len(items), label=name, key=key, fields=fields, notes=notes))
        items.append(ImportItem(label=name, status="created"))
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
                        label=entry.label, status="skipped", notes=(_CODE_EMAIL_NOTE.format(key=entry.key),)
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


@frozen
class _SkippedTemplate:
    count: str
    note: str


def _skipped(converted: ConvertedTemplate) -> _SkippedTemplate | None:
    if not converted.has_content:
        return _SkippedTemplate(count="no_content", note="This template has no content in Mailtrap.")
    if converted.skip_reason:
        return _SkippedTemplate(count="unconverted", note=converted.skip_reason)
    return None


def _fetch_domains(client: MailtrapClient) -> Iterator[ImportPage]:
    domains = client.rows("/api/domains")
    yield ImportPage(processed=len(domains), save=partial(_save_domains, domains))


def _save_domains(domains: list[dict[str, Any]]) -> SavedPage:
    # Anyone who can read the run reads these results, and the sender list checks access, so they name no sender.
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for domain in sorted(domains, key=lambda row: str(row.get("domain_name") or "").lower()):
        name = str(domain.get("domain_name") or "").strip().lower()
        if not name:
            continue
        if domain.get("demo") is True or domain.get("compliance_status") in ("demo", "demo_exhausted"):
            counts["demo"] += 1
            notes: tuple[str, ...] = ("This is a Mailtrap demo domain. It can't send from PostHog.",)
        else:
            counts["needs_setup"] += 1
            notes = (
                "Add this domain in PostHog to get its DNS records, or check them there if you already have.",
                *_mailtrap_notes(domain),
            )
        items.append(ImportItem(label=name, status="listed", url="/workflows/channels", notes=notes))
    return SavedPage(imported=0, counts=dict(counts), items=tuple(items))


def _mailtrap_notes(domain: Mapping[str, Any]) -> list[str]:
    records = [record for record in domain.get("dns_records") or [] if isinstance(record, dict)]
    notes = _record_notes(records)
    if domain.get("dns_verified") is not True:
        notes.append("Mailtrap hasn't verified this domain's DNS records.")
    if any(_first_label(record) == MAIL_FROM_DEFAULT for record in records):
        notes.append(
            f"Mailtrap already uses the {MAIL_FROM_DEFAULT} subdomain here. Choose a different MAIL FROM subdomain in "
            "PostHog, or both tools will share one record and one of them will break."
        )
    if domain.get("open_tracking_enabled") is False:
        notes.append(
            "Mailtrap doesn't track opens for email from this domain. Turn off open tracking for this sender in PostHog "
            "to keep it that way."
        )
    if domain.get("auto_unsubscribe_link_enabled") is True:
        notes.append(
            "Mailtrap adds an unsubscribe link to email from this domain, and PostHog doesn't. Add one to marketing "
            "templates."
        )
    return notes


def _record_notes(records: list[dict[str, Any]]) -> list[str]:
    # DMARC and SPF cover the whole domain, not only Mailtrap's mail, so they stay after the move.
    dmarc = [record for record in records if _first_label(record) == "_dmarc"]
    # Inbound mail still arrives through this record after outbound sending moves.
    inbound = [record for record in records if record.get("key") == "inbound_mx"]
    spf = [record for record in records if _first_label(record) == "" and str(record.get("type")).upper() == "TXT"]
    own = [record for record in records if record not in dmarc and record not in spf and record not in inbound]
    notes: list[str] = []
    if own:
        shown = ", ".join(
            f"{str(record.get('type') or '?').upper()} {record.get('name') or record.get('domain') or ''}".strip()
            for record in own[:6]
        )
        more = f" and {len(own) - 6} more" if len(own) > 6 else ""
        notes.append(
            f"Mailtrap's own records here: {shown}{more}. Keep them until nothing sends through Mailtrap, then remove "
            "them."
        )
    if dmarc:
        notes.append("Keep your DMARC record (_dmarc). It protects the domain whichever tool sends.")
    if inbound:
        notes.append("Keep the inbound MX record until you move inbound mail away from Mailtrap.")
    if spf:
        notes.append(
            "Your SPF record includes Mailtrap. Once nothing sends through Mailtrap, remove only Mailtrap's include "
            "from it."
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
