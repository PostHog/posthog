"""Imports suppressions, mailing list opt-outs and members, templates and the domain list from Mailgun.

Mailgun keeps suppressions, mailing lists and templates per region and mostly per domain, while PostHog keeps them per
team. So every step walks a sorted list of targets (a domain, a list, or an account's templates) and its checkpoint
names the target and the page inside it. Merging domains can only block more email than Mailgun does, never less.

Mailgun's API has no automations, so nothing here makes a workflow. List members become people only in the
contacts step, matched by email.
"""

import re
import json
import time
import hashlib
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import field, replace
from datetime import datetime
from email.utils import parseaddr, parsedate_to_datetime
from functools import partial
from typing import Any

from django.db import transaction

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord

from products.messaging.backend.models.message_preferences import ALL_MESSAGE_PREFERENCE_CATEGORY_ID
from products.messaging.backend.models.message_suppression import SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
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
from products.messaging.backend.provider_imports.contacts import (
    CONTACT_COUNT_LABELS,
    ContactCollector,
    ContactList,
    new_people_page,
    new_people_step,
    save_contact_lists,
)
from products.messaging.backend.provider_imports.domain_setup import (
    DOMAIN_CHECK_BUDGET_SECONDS,
    MAIL_FROM_DEFAULT,
    ProviderDomain,
    can_add,
    domain_setup_step,
    plan_domain_setup,
    record_label,
    save_domain_setup,
    sender_url,
    senders_by_domain,
)
from products.messaging.backend.provider_imports.emails import exact_email, normalized_email
from products.messaging.backend.provider_imports.imported_senders import apply_sender
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.provider_imports.mailgun_templates import ConvertedVersion, convert_version
from products.messaging.backend.services.imported_data import (
    ImportedCategory,
    ImportedSuppression,
    code_email_keys,
    import_categories,
    import_opt_outs,
    import_suppressions,
)
from products.messaging.backend.services.mailgun_client import (
    DOMAIN_PAGE_SIZE,
    SUPPRESSION_PAGE_SIZE,
    TEMPLATE_PAGE_SIZE,
    MailgunAPIError,
    MailgunClient,
    MailgunKeyRejected,
    MailgunNotFound,
    MailgunRateLimited,
    MailgunRegion,
    quoted,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design
from products.workflows.backend.facade.people_import import MAX_SOURCE_NAME_LENGTH

# The key check runs on the request path, so it gets a short timeout and doesn't wait out a rate limit.
CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
MISSING_KEY_MESSAGE = "Enter your Mailgun API key. PostHog doesn't keep it between imports."
EXPIRED_KEY_MESSAGE = "PostHog deleted the Mailgun API key when this import ended. Start a new import."
INVALID_KEY_MESSAGE = (
    "Mailgun rejected this API key. A domain sending key can't read your data, so use an account API key from your "
    "Mailgun API keys page. Check that you copied all of it and that it's still active."
)
CANNOT_READ_MESSAGE = (
    "This Mailgun API key can't read {what}. Its role is probably Analyst, which has no access to suppressions. Use "
    "a key with the Support, Developer or Admin role, or leave {what} out of this import."
)
LOST_ACCESS_MESSAGE = (
    "Mailgun stopped accepting this API key during the import. Check it's still active and import again."
)
RATE_LIMITED_MESSAGE = "Mailgun kept asking PostHog to slow down. Import again later."
NO_DOMAINS_MESSAGE = (
    "Mailgun has no domains for this key in the {regions} region. Everything PostHog imports belongs to a domain, so "
    "nothing would come across. Check which region your domains are in on Mailgun's domains page and choose it."
)
CONTACTS_FLAG = "workflows-mailgun-contacts-import"
# Each list becomes its own cohort, and the contacts step saves them all in one transaction.
MAX_CONTACT_LISTS = 500
TOO_MANY_LISTS_MESSAGE = (
    f"This account has more than {MAX_CONTACT_LISTS} mailing lists, more than one contacts import takes. Upload the "
    "lists you need as CSV files instead."
)
# Mailgun ends a list with an empty page, so a full page that names no next page was cut short.
LISTS_CUT_SHORT_MESSAGE = "Mailgun didn't return all your mailing lists. Import again in a few minutes."
LIST_CUT_SHORT_MESSAGE = "{name}: Mailgun didn't return everything. Import again in a few minutes."
LIST_CHANGED_MESSAGE = (
    "{name}: Mailgun didn't return the whole list, so no cohort changed. Import again in a few minutes."
)
OPT_OUTS_MISSING_MESSAGE = (
    "Mailgun couldn't find {place}, so its {what} weren't read. Import again later, or leave Contacts out of this "
    "import."
)
IMPORT_TAG = "imported-from-mailgun"
COMPLAINT_REASON_PREFIX = "Imported from Mailgun (spam complaint on "
REGION_SETTING = "region"
VERSIONS_SETTING = "template_versions"
LISTS_SETTING = "mailing_lists"
LISTS_WITH_MEMBERS = "with_members"
ALL_LISTS = "all"
ALL_REGIONS = "both"
ALL_VERSIONS = "all"
ACTIVE_VERSION = "active"
ALL_TAGS = "*"
SANDBOX_NOTE = "This is a Mailgun sandbox domain. It can't send from PostHog."
TEMPLATE_KEY_MAX_LENGTH = 400
VERSIONED_TEMPLATE_PAGE_SIZE = 10
_MAX_KEY_NAME_LENGTH = 150
CATEGORY_KEY_MAX_LENGTH = 64
_UNSAFE_IN_KEY = re.compile(r"[^A-Za-z0-9_-]+")
_MAX_NOTED_ITEMS = 5
CONTACT_OPT_OUT_STEPS = ("bounces", "complaints", "unsubscribes", "mailing_lists")
_STEPS_NEEDING_SUPPRESSION_ROLE = {step: step for step in ("bounces", "complaints", "unsubscribes")}


def _position_key(region: str, owner: str, name: str) -> str:
    # The separator sorts below every character in a name, so the key sorts field by field.
    return "\x00".join((region, owner, name))


@frozen
class _Target:
    """One thing a step reads page by page. Fields sort in this order, so a checkpoint keeps its place between runs."""

    region: MailgunRegion
    # The subaccount that owns it, or "" for the main account.
    owner: str
    name: str
    path: str
    params: Mapping[str, Any] = field(default_factory=dict)
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def position(self) -> str:
        return _position_key(self.region.value, self.owner, self.name)

    @property
    def on_behalf_of(self) -> str | None:
        return self.owner or None


class MailgunImportProvider(ImportProvider):
    key = ImportProviderKey.MAILGUN.value
    label = ImportProviderKey.MAILGUN.label
    retains_credentials = False
    resumes_after_failure = True
    feature_flag = "workflows-mailgun-import"
    api_key_label = "Mailgun API key"
    api_key_help = (
        "Use an account API key. A domain sending key can't read your data. If your plan has key roles, choose "
        "Support: it's the smallest role that can read everything here, though Mailgun also lets it make changes. "
        "PostHog only reads from your account, deletes the key as soon as the import ends, and asks for it again next "
        "time."
    )
    api_key_url = "https://app.mailgun.com/settings/api_security"
    not_imported = (
        "Mailgun has no automations to import. Routes, webhooks, tracking settings, send history and stats "
        "stay in Mailgun, so rebuild what you need."
    )
    next_steps = (
        "Add each sending domain in PostHog, unless the import added it, and publish its DNS records. PostHog signs "
        "mail with its own keys, so this needs new records. Leave your Mailgun records in place while you move.",
        "Open each template with notes and fix what they mention, then send yourself a test.",
        "Mailgun automatically adds an unsubscribe footer on some domains, and PostHog doesn't. Add an unsubscribe "
        "link to marketing templates if the domain list mentions this.",
        "Make a template transactional and change your app to send it through PostHog. Pass the values Mailgun took "
        "from t:variables and recipient-variables as variables. Start with a low-risk email.",
        "Recipients see the imported list and tag names on the email preferences page. Rename any you don't want "
        "them to see.",
        "If you send a lot of email, move it over several days. Mailbox providers slow down mail from a sender "
        "whose volume jumps.",
        "Once nothing sends through Mailgun, remove its DNS records and delete the API key you created for this import.",
    )
    settings = (
        ImportSettingSpec(
            key=REGION_SETTING,
            label="Mailgun region",
            help=(
                "Mailgun keeps data in each region apart. PostHog only sends your key to the region you choose. Your "
                "domains' page in Mailgun shows which region they're in."
            ),
            choices=(
                ImportSettingChoice(value=MailgunRegion.US.value, label="US (api.mailgun.net)"),
                ImportSettingChoice(value=MailgunRegion.EU.value, label="EU (api.eu.mailgun.net)"),
                ImportSettingChoice(value=ALL_REGIONS, label="Both US and EU"),
            ),
        ),
        ImportSettingSpec(
            key=VERSIONS_SETTING,
            label="Template versions",
            help=(
                "Mailgun sends a template's active version unless a send names another. Import the rest if your app "
                "names a version when it sends."
            ),
            choices=(
                ImportSettingChoice(value=ACTIVE_VERSION, label="Active version only"),
                ImportSettingChoice(value=ALL_VERSIONS, label="Every version, each as its own template"),
            ),
            default=ACTIVE_VERSION,
        ),
        ImportSettingSpec(
            key=LISTS_SETTING,
            label="Mailing lists",
            help="Each list you import becomes a category your recipients see on their preferences page.",
            choices=(
                ImportSettingChoice(value=LISTS_WITH_MEMBERS, label="Only lists with members"),
                ImportSettingChoice(value=ALL_LISTS, label="Every list, including empty ones"),
            ),
            default=LISTS_WITH_MEMBERS,
        ),
    )
    steps = (
        ImportStepSpec(
            key="bounces",
            label="Bounces",
            description=(
                "Adds every bounced address, from every domain, to your PostHog suppression list. These block all "
                "email, as they do in Mailgun."
            ),
            count_labels=(
                ("bounced", "Hard bounces, which block all email"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="complaints",
            label="Spam complaints",
            description=(
                "Adds every address that complained, from every domain, to your PostHog suppression list. These "
                "block marketing email only, while Mailgun blocks all email to them."
            ),
            count_labels=(
                ("complained", "Spam complaints, which block marketing email only"),
                ("already_present", "Already in PostHog, left as they are"),
                ("invalid", "Skipped because the address isn't valid"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="unsubscribes",
            label="Unsubscribes",
            description=(
                "Opts people who unsubscribed from a domain out of all marketing email. People who unsubscribed from "
                "a tag are opted out of a message category named after it."
            ),
            count_labels=(
                ("opted_out", "People with a new opt-out"),
                ("already_opted_out", "People already opted out in PostHog, left as they are"),
                ("from_tags", "People who only unsubscribed from certain tags"),
                ("tag_categories", "New categories for tags"),
                ("invalid", "Skipped because the address isn't valid"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="allowlists",
            label="Allowlists",
            description=(
                "Lists what each domain allows. PostHog has no allowlist, so a bounce here can still suppress these "
                "addresses. Nothing is changed in PostHog."
            ),
            count_labels=(
                ("addresses", "Allowed addresses"),
                ("domains", "Allowed domains"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="mailing_lists",
            label="Mailing lists",
            description=(
                "Creates a marketing message category for each list, and opts out the members who left it. This "
                "step reads only those members and doesn't create people."
            ),
            count_labels=(
                ("created", "New categories"),
                ("matched", "Matched an existing category"),
                ("already_present", "Already in PostHog, left as they are"),
                ("empty_lists", "Empty lists, not imported"),
                ("opted_out", "People with a new list opt-out"),
                ("already_opted_out", "People already opted out in PostHog, left as they are"),
                ("members", "List members in Mailgun"),
                ("missing_lists", "Lists Mailgun couldn't find, skipped"),
            ),
        ),
        # Needs the opt-out steps in the same run and before it, so no imported member can be sent email they left or
        # that bounced in Mailgun.
        ImportStepSpec(
            key="contacts",
            label="Contacts",
            description=(
                "Matches each mailing list member to a person in PostHog by email and fills in their name and list "
                "variables where PostHog has none. Fills a cohort with the members subscribed to any list, and one "
                "with each list's subscribed members. Needs Bounces, Spam complaints, Unsubscribes and Mailing lists "
                "selected too, so no one who left in Mailgun gets marketing email."
            ),
            count_labels=CONTACT_COUNT_LABELS,
            requires=CONTACT_OPT_OUT_STEPS,
            requires_fresh=True,
            needs=CONTACT_OPT_OUT_STEPS,
            counts_as_events=True,
            feature_flag=CONTACTS_FLAG,
        ),
        new_people_step("Mailgun", CONTACTS_FLAG),
        domain_setup_step(
            "Mailgun",
            "Templates from this import use it, and can send once PostHog verifies it.",
            extra_counts=(
                ("sandbox", "Mailgun sandbox domains, not for PostHog"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="templates",
            label="Templates",
            description=(
                "Copies account and domain templates into your PostHog library, converted to Liquid, and notes "
                "anything to review. Templates you already have here stay as they are, and none of them send on "
                "their own."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("no_content", "Skipped because they have no content"),
                ("missing", "Mailgun couldn't find these, skipped"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
        ImportStepSpec(
            key="domains",
            label="Sending domains",
            description=(
                "Lists your Mailgun domains, their DNS records, and which of them can already send from PostHog. "
                "Domains can't be copied, because PostHog signs mail with its own keys."
            ),
            count_labels=(
                ("ready", "Ready to send from PostHog"),
                ("needs_setup", "Need new DNS records"),
                ("sandbox", "Mailgun sandbox domains, not for PostHog"),
                ("missing_domains", "Domains Mailgun couldn't find, skipped"),
            ),
        ),
    )

    def check_credentials(
        self, team_id: int, api_key: str | None, settings: Mapping[str, str], steps: Sequence[str]
    ) -> ImportCredentials:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
        if not api_key.isascii():
            raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE)
        regions = _regions(settings)
        regions_with_domains = 0
        for region in regions:
            client = MailgunClient(api_key, region, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0)
            with _translated_errors(INVALID_KEY_MESSAGE):
                domains = client.get("/v4/domains", {"limit": 1, "include_subaccounts": "true"}).get("items") or []
            regions_with_domains += bool(domains)
            # Mailgun's Analyst role reads domains and templates, but not suppressions, so ask before the run starts.
            first = domains[0] if domains and isinstance(domains[0], dict) else {}
            if domain := first.get("name"):
                for step in steps:
                    if what := _STEPS_NEEDING_SUPPRESSION_ROLE.get(step):
                        with _translated_errors(CANNOT_READ_MESSAGE.format(what=what)):
                            _probe(client, domain, what, first.get("subaccount_id"))
        if regions and not regions_with_domains:
            raise ImportCredentialsInvalid(
                NO_DOMAINS_MESSAGE.format(regions=" or ".join(region.value.upper() for region in regions))
            )
        return ImportCredentials(api_key=api_key)

    def check_domain_setup(
        self, team_id: int, organization_id: str, api_key: str | None, settings: Mapping[str, str]
    ) -> DomainSetupCheck:
        if not api_key:
            raise ImportCredentialsMissing(MISSING_KEY_MESSAGE)
        if not api_key.isascii():
            raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE)
        team_domains = set(senders_by_domain(team_id))
        names: list[str] = []
        deadline = time.monotonic() + DOMAIN_CHECK_BUDGET_SECONDS
        for region in _regions(settings):
            client = MailgunClient(api_key, region, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0)
            skip = 0
            while True:
                if time.monotonic() > deadline:
                    return plan_domain_setup(organization_id, names, checked_all=False)
                with _translated_errors(INVALID_KEY_MESSAGE):
                    body = client.get(
                        "/v4/domains",
                        {"limit": DOMAIN_PAGE_SIZE, "skip": skip, "sort": "name:asc", "include_subaccounts": "true"},
                    )
                items = [item for item in body.get("items") or [] if isinstance(item, dict)]
                names.extend(
                    name
                    for domain in items
                    if _is_active(domain)
                    and can_add(name := str(domain.get("name") or "").strip().lower(), team_domains)
                )
                skip += len(items)
                if not items or skip >= int(body.get("total_count") or 0):
                    break
        return plan_domain_setup(organization_id, names)

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_KEY_MESSAGE)
        clients = {region: MailgunClient(context.api_key, region) for region in _regions(context.settings)}
        with _translated_errors(LOST_ACCESS_MESSAGE):
            match step:
                case "bounces":
                    yield from _fetch_suppression_list(clients, context, checkpoint, "bounces", _save_bounces)
                case "complaints":
                    yield from _fetch_suppression_list(clients, context, checkpoint, "complaints", _save_complaints)
                case "unsubscribes":
                    yield from _fetch_suppression_list(clients, context, checkpoint, "unsubscribes", _save_unsubscribes)
                case "allowlists":
                    yield from _fetch_suppression_list(clients, context, checkpoint, "whitelists", _save_allowlist)
                case "mailing_lists":
                    yield from _fetch_mailing_lists(clients, context, checkpoint)
                case "contacts":
                    yield from _fetch_contacts(clients, context)
                case "new_people":
                    yield ImportPage(processed=0, save=new_people_page)
                case "templates":
                    yield from _fetch_templates(clients, context, checkpoint)
                case "domains":
                    yield from _fetch_domains(clients, context, checkpoint, _save_domain)
                case "domain_setup":
                    yield from _fetch_domains(clients, context, checkpoint, _save_domain_setup)
                case _:
                    raise UnknownImportStep(f"Mailgun has no import step named {step}.")


def _probe(client: MailgunClient, domain: str, what: str, owner: Any) -> None:
    try:
        client.get(f"/v3/{quoted(domain)}/{what}", {"limit": 1}, str(owner) if owner else None)
    except MailgunNotFound:
        pass


@contextmanager
def _translated_errors(rejected_message: str) -> Iterator[None]:
    try:
        yield
    except MailgunKeyRejected as e:
        raise ImportCredentialsInvalid(rejected_message) from e
    except MailgunRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except MailgunAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


def _regions(settings: Mapping[str, str]) -> tuple[MailgunRegion, ...]:
    region = settings.get(REGION_SETTING)
    if region == ALL_REGIONS:
        return (MailgunRegion.US, MailgunRegion.EU)
    return (MailgunRegion(region),) if region else ()


def _position(target: _Target, after: str | None = None) -> StepCheckpoint:
    position: StepCheckpoint = {"region": target.region.value, "owner": target.owner, "name": target.name}
    if after:
        position["after"] = after
    return position


def _remaining_targets(targets: list[_Target], checkpoint: StepCheckpoint | None) -> tuple[list[_Target], str | None]:
    """The targets still to read, and the page to start the first one from. A target deleted since the checkpoint moves
    the step on to the next one."""
    ordered = sorted(targets, key=lambda target: target.position)
    if not checkpoint:
        return ordered, None
    saved = _position_key(
        str(checkpoint.get("region", "")), str(checkpoint.get("owner", "")), str(checkpoint.get("name", ""))
    )
    remaining = [target for target in ordered if target.position >= saved]
    after = checkpoint.get("after") if remaining and remaining[0].position == saved else None
    return remaining, str(after) if after else None


def _read_targets(
    clients: Mapping[MailgunRegion, MailgunClient],
    targets: list[_Target],
    checkpoint: StepCheckpoint | None,
    read_items: Callable[[MailgunClient, _Target, list[dict[str, Any]]], list[dict[str, Any]]] | None,
    save: Callable[[_Target, list[dict[str, Any]], bool], SavedPage],
    on_missing: Callable[[_Target], SavedPage],
    *,
    complete: bool = False,
    count_targets: bool = False,
) -> Iterator[ImportPage]:
    """With `complete`, a target's read that was cut short raises instead of counting as the end. `count_targets` counts
    each target as one record read, not each item on it."""
    remaining, first_after = _remaining_targets(targets, checkpoint)
    if not remaining:
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0))
        return
    for index, target in enumerate(remaining):
        following = remaining[index + 1] if index + 1 < len(remaining) else None
        after_target = _position(following) if following else None
        client = clients[target.region]
        after = first_after if index == 0 else None
        is_first_page = after is None
        while True:
            try:
                page = client.page(target.path, dict(target.params), after, target.on_behalf_of)
            except MailgunNotFound:
                yield ImportPage(processed=0, save=partial(on_missing, target), checkpoint=after_target)
                break
            if complete and not page.next_after and len(page.items) >= int(target.params["limit"]):
                raise ImportProviderUnavailable(LIST_CUT_SHORT_MESSAGE.format(name=target.name))
            items = read_items(client, target, page.items) if read_items else page.items
            yield ImportPage(
                processed=int(is_first_page) if count_targets else len(page.items),
                save=partial(save, target, items, is_first_page),
                checkpoint=_position(target, page.next_after) if page.next_after else after_target,
            )
            if not page.next_after:
                break
            after = page.next_after
            is_first_page = False


def _domain_targets(
    clients: Mapping[MailgunRegion, MailgunClient],
    suffix: str,
    params: Mapping[str, Any] | None = None,
    *,
    complete: bool = False,
) -> list[_Target]:
    return [
        _Target(
            region=region,
            owner=str(domain.get("subaccount_id") or ""),
            name=str(domain["name"]),
            path=f"/v3/{quoted(str(domain['name']))}/{suffix}",
            params=params or {},
            details=domain,
        )
        for region, client in clients.items()
        for domain in client.domains(complete=complete)
        if domain.get("name")
    ]


def _missing_domain(target: _Target) -> SavedPage:
    place = target.name or "Account templates"
    return SavedPage(
        imported=0,
        counts={"missing_domains": 1},
        warnings=(f"{place}: Mailgun couldn't find this, so nothing imported from it. Import again.",),
    )


def _timestamp(value: Any) -> datetime | None:
    try:
        return parsedate_to_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _clean(value: Any) -> str:
    return str(value or "").replace("\x00", "")


def _as_sentence(value: Any) -> str:
    # Notes follow in the same paragraph, so a description without end punctuation would run into them.
    text = _clean(value).strip()
    return text if not text or text[-1] in ".!?" else f"{text}."


def _fetch_suppression_list(
    clients: Mapping[MailgunRegion, MailgunClient],
    context: ImportContext,
    checkpoint: StepCheckpoint | None,
    list_name: str,
    save: Callable[[ImportContext, _Target, list[dict[str, Any]], bool], SavedPage],
) -> Iterator[ImportPage]:
    blocks_contacts = "contacts" in context.steps and list_name in CONTACT_OPT_OUT_STEPS
    yield from _read_targets(
        clients,
        _domain_targets(clients, list_name, {"limit": SUPPRESSION_PAGE_SIZE}, complete=blocks_contacts),
        checkpoint,
        None,
        partial(save, context),
        partial(_missing_opt_outs, list_name) if blocks_contacts else _missing_domain,
        complete=blocks_contacts,
    )


def _missing_opt_outs(list_name: str, target: _Target) -> SavedPage:
    # Skipping the domain would let its members become people without the opt-outs it holds.
    raise ImportProviderUnavailable(OPT_OUTS_MISSING_MESSAGE.format(place=target.name, what=list_name))


def _save_bounces(context: ImportContext, target: _Target, items: list[dict[str, Any]], _first: bool) -> SavedPage:
    imported: dict[str, ImportedSuppression] = {}
    invalid = 0
    for item in items:
        email = normalized_email(item.get("address"))
        if email is None:
            invalid += 1
            continue
        code, error = _clean(item.get("code")), _clean(item.get("error"))
        imported[email] = ImportedSuppression(
            identifier=email,
            source=SuppressionSource.BOUNCE,
            reason=f"Imported from Mailgun (bounced on {target.name})",
            suppressed_at=_timestamp(item.get("created_at")),
            diagnostic=" ".join(part for part in (code, error) if part) or None,
        )
    # A complaint row keeps its source, so removing it still asks for confirmation, and gains the hard bounce.
    result = import_suppressions(context.team_id, imported.values(), context.created_by_id)
    return SavedPage(
        imported=result.total_added,
        counts={
            "bounced": result.added.get(SuppressionSource.BOUNCE, 0),
            "already_present": result.already_present,
            "invalid": invalid,
        },
    )


def _save_complaints(context: ImportContext, target: _Target, items: list[dict[str, Any]], _first: bool) -> SavedPage:
    imported: dict[str, ImportedSuppression] = {}
    invalid = 0
    for item in items:
        email = normalized_email(item.get("address"))
        if email is None:
            invalid += 1
            continue
        imported[email] = ImportedSuppression(
            identifier=email,
            source=SuppressionSource.COMPLAINT,
            reason=f"{COMPLAINT_REASON_PREFIX}{target.name})",
            suppressed_at=_timestamp(item.get("created_at")),
        )
    result = import_suppressions(context.team_id, imported.values(), context.created_by_id)
    return SavedPage(
        imported=result.total_added,
        counts={
            "complained": result.added.get(SuppressionSource.COMPLAINT, 0),
            "already_present": result.already_present,
            "invalid": invalid,
        },
    )


def _readable_name(slug: str) -> str:
    words = " ".join(slug.replace("-", " ").replace("_", " ").split())
    return words[:1].upper() + words[1:]


def _tag_category(tag: str) -> ImportedCategory:
    return ImportedCategory(
        key=_category_key("mailgun_tag_", tag),
        name=_readable_name(tag)[:128] or tag[:128] or ALL_TAGS,
        description=f"Imported from Mailgun. People unsubscribed from email tagged {tag}.",
        public_description="",
    )


def _category_key(prefix: str, value: str) -> str:
    return f"{prefix}{hashlib.sha256(value.encode()).hexdigest()}"[:CATEGORY_KEY_MAX_LENGTH]


def _save_unsubscribes(
    context: ImportContext, _target: _Target, items: list[dict[str, Any]], _first: bool
) -> SavedPage:
    everything: set[str] = set()
    tags_by_email: dict[str, set[str]] = {}
    invalid = 0
    for item in items:
        email = exact_email(item.get("address"))
        if email is None:
            invalid += 1
            continue
        tags = {_clean(tag) for tag in item.get("tags") or [] if tag}
        # Mailgun's own default for an unsubscribe with no tag is every message from the domain.
        if not tags or ALL_TAGS in tags:
            everything.add(email)
        else:
            tags_by_email.setdefault(email, set()).update(tags)

    categories = {tag: _tag_category(tag) for tags in tags_by_email.values() for tag in tags}
    result = import_categories(context.team_id, categories.values(), context.created_by_id, context.category_matches)
    opt_outs: dict[str, list[str]] = {email: [ALL_MESSAGE_PREFERENCE_CATEGORY_ID] for email in everything}
    for email, tags in tags_by_email.items():
        if email not in everything:
            opt_outs[email] = [
                result.ids_by_key[categories[tag].key]
                for tag in sorted(tags)
                if categories[tag].key in result.ids_by_key
            ]
    changed = import_opt_outs(context.team_id, opt_outs, context.created_by_id)
    return SavedPage(
        imported=changed,
        category_matches=result.matches,
        counts={
            "opted_out": changed,
            "already_opted_out": sum(1 for categories in opt_outs.values() if categories) - changed,
            "from_tags": len(set(tags_by_email) - everything),
            "tag_categories": result.created,
            "invalid": invalid,
        },
    )


def _save_allowlist(context: ImportContext, target: _Target, items: list[dict[str, Any]], first: bool) -> SavedPage:
    addresses = [
        email for item in items if item.get("type") != "domain" and (email := normalized_email(item.get("value")))
    ]
    domains = [_clean(item.get("value")) for item in items if item.get("type") == "domain"]
    # Matching against the suppression list would let a workflow-only key learn who is suppressed, so this only points
    # at the list.
    notes: list[str] = []
    if addresses:
        notes.append("Check your PostHog suppression list for any of these addresses you still want to email.")
    if domains and first:
        notes.append(f"Allowed domains: {', '.join(domains[:_MAX_NOTED_ITEMS])}.")
    return SavedPage(
        imported=0,
        counts={"addresses": len(addresses), "domains": len(domains)},
        items=(
            (
                ImportItem(
                    label=target.name,
                    status="listed",
                    url="/workflows/opt-outs",
                    notes=(
                        "Mailgun never adds these to its bounce list. PostHog has no allowlist, so a bounce here "
                        "suppresses them. Test addresses that are meant to bounce will need removing.",
                        *notes,
                    ),
                ),
            )
            if items and first
            else ()
        ),
    )


def _owners(client: MailgunClient, *, complete: bool = False) -> list[str]:
    return ["", *client.subaccount_ids(complete=complete)]


def _list_targets(
    clients: Mapping[MailgunRegion, MailgunClient], params: Mapping[str, Any], *, complete: bool
) -> Iterator[_Target]:
    for region, client in clients.items():
        for owner in _owners(client, complete=complete):
            after: str | None = None
            while True:
                page = client.page("/v3/lists/pages", {"limit": TEMPLATE_PAGE_SIZE}, after, owner or None)
                for mailing_list in page.items:
                    if address := mailing_list.get("address"):
                        yield _Target(
                            region=region,
                            owner=owner,
                            name=str(address),
                            path=f"/v3/lists/{quoted(str(address))}/members/pages",
                            params={**params, "limit": TEMPLATE_PAGE_SIZE},
                            details=mailing_list,
                        )
                if page.next_after is None:
                    if complete and len(page.items) >= TEMPLATE_PAGE_SIZE:
                        raise ImportProviderUnavailable(LISTS_CUT_SHORT_MESSAGE)
                    break
                after = page.next_after


def _fetch_mailing_lists(
    clients: Mapping[MailgunRegion, MailgunClient], context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    contacts = "contacts" in context.steps
    targets = list(_list_targets(clients, {"subscribed": "false"}, complete=contacts))
    empty: list[_Target] = []
    if context.settings.get(LISTS_SETTING, LISTS_WITH_MEMBERS) == LISTS_WITH_MEMBERS:
        with_members: list[_Target] = []
        for target in targets:
            (with_members if int(target.details.get("members_count") or 0) else empty).append(target)
        targets = with_members
    if empty and not checkpoint:
        first = min(targets, key=lambda target: target.position, default=None)
        yield ImportPage(
            processed=len(empty),
            save=lambda: SavedPage(imported=0, counts={"empty_lists": len(empty)}),
            checkpoint=_position(first) if first else None,
        )
        if first is None:
            return
    yield from _read_targets(
        clients,
        targets,
        checkpoint,
        None,
        partial(_save_list_members, context),
        _missing_list,
        complete=contacts,
        count_targets=True,
    )


def _fetch_contacts(clients: Mapping[MailgunRegion, MailgunClient], context: ImportContext) -> Iterator[ImportPage]:
    # Each list's cohort fills in one go, so the step reads every member before it saves, and a retry reads them again.
    targets: list[_Target] = []
    for target in _list_targets(clients, {}, complete=True):
        if len(targets) >= MAX_CONTACT_LISTS:
            raise ImportTooLarge(TOO_MANY_LISTS_MESSAGE)
        targets.append(target)
    if not targets:
        yield ImportPage(processed=0, save=lambda: SavedPage(imported=0))
        return
    contacts = ContactCollector()
    lists: list[ContactList] = []
    left_by_list: list[tuple[_Target, list[str]]] = []
    # By region, every member's address and whether they're still subscribed to one of its lists. A region that lists
    # nothing has no entry, because a subaccount Mailgun temporarily can't find must not empty its cohort.
    members: dict[MailgunRegion, dict[str, bool]] = {target.region: {} for target in targets}
    read = 0
    for target in sorted(targets, key=lambda target: target.position):
        subscribed: list[dict[str, str]] = []
        left: list[str] = []
        for page in _member_pages(clients[target.region], target):
            read += len(page)
            for member in page:
                row = contacts.add(member.get("address"), _member_properties(member))
                if row is None:
                    continue
                address, stays = row["email"].lower(), member.get("subscribed") is True
                members[target.region][address] = members[target.region].get(address, False) or stays
                if stays:
                    subscribed.append(row)
                elif email := exact_email(member.get("address")):
                    left.append(email)
        lists.append(_contact_list(target, tuple(subscribed)))
        left_by_list.append((target, left))
    everyone = contacts.everyone
    # The first list sends everyone's events, whichever region they're in.
    first, *others = sorted(members, key=lambda region: -len(members[region]))
    yield ImportPage(
        processed=read,
        save=partial(
            _save_contacts,
            context,
            replace(
                _members_list(clients[first], everyone, members[first]),
                repeats_merged=contacts.repeats_merged,
                invalid_skipped=contacts.invalid_skipped,
            ),
            [
                *(
                    _members_list(
                        clients[region],
                        tuple(row for row in everyone if row["email"].lower() in members[region]),
                        members[region],
                    )
                    for region in others
                ),
                *lists,
            ],
            left_by_list,
            contacts.other_spellings,
        ),
    )


def _members_list(client: MailgunClient, rows: tuple[dict[str, str], ...], members: Mapping[str, bool]) -> ContactList:
    """A cohort of the people in `rows` who are subscribed to a list in this region. Someone who left every list joins
    no cohort, because no list's category would stop a send to it. Each region of each account has its own cohort, so
    importing one never empties another's."""
    place = f"{client.region.value.upper()}, {_account_domain(client)}"
    return ContactList(
        cohort_name=f"Mailgun list members ({place})",
        cohort_description=f"Imported from Mailgun list members ({place}).",
        source=f"your Mailgun list members ({place})",
        rows=rows,
        non_members=frozenset(address for row in rows if not members.get(address := row["email"].lower(), False)),
    )


def _account_domain(client: MailgunClient) -> str:
    """The account's oldest sandbox domain, which Mailgun creates with the account and never lets anyone delete, or its
    oldest domain without one. Mailgun gives an API key no account ID, and a domain belongs to one account. When every
    domain belongs to subaccounts, the name says whose key read them, because a subaccount's own key reads them too."""
    domains = [domain for domain in client.domains(complete=True) if domain.get("name")]
    own = [domain for domain in domains if not domain.get("subaccount_id")]
    sandboxes = [domain for domain in own or domains if domain.get("type") == "sandbox"]

    def age(domain: Mapping[str, Any]) -> tuple[float, str]:
        created = _timestamp(domain.get("created_at"))
        return (created.timestamp() if created else float("inf"), str(domain["name"]))

    if not domains:
        return "no domain"
    reader = "" if own else ", subaccounts" if client.subaccount_ids(complete=True) else ", subaccount"
    return f"{min(sandboxes or own or domains, key=age)['name']}{reader}"


def _member_pages(client: MailgunClient, target: _Target) -> Iterator[list[dict[str, Any]]]:
    """Every page of a list's members. A read that can't be complete raises, because the cohort is set to exactly
    what this returns."""
    incomplete = LIST_CHANGED_MESSAGE.format(name=target.name)
    after: str | None = None
    read = 0
    while True:
        try:
            page = client.page(target.path, dict(target.params), after, target.on_behalf_of)
        except MailgunNotFound as e:
            # A list deleted since it was listed is gone on the retry, and a temporary 404 has passed.
            raise ImportProviderUnavailable(incomplete) from e
        read += len(page.items)
        yield page.items
        if page.next_after is None:
            break
        after = page.next_after
    if len(page.items) >= TEMPLATE_PAGE_SIZE:
        raise ImportProviderUnavailable(incomplete)
    if read < int(target.details.get("members_count") or 0):
        # Members can be deleted while the list is read, so the count is read again before the list counts as cut short.
        body = client.get(f"/v3/lists/{quoted(target.name)}", None, target.on_behalf_of)
        members = _as_dict(body.get("list")).get("members_count")
        if not isinstance(members, int) or read < members:
            raise ImportProviderUnavailable(incomplete)


def _member_properties(member: Mapping[str, Any]) -> dict[str, Any]:
    variables = member.get("vars")
    # Mailgun returns the variables as an object or as a JSON string, depending on how they were added.
    if isinstance(variables, str):
        try:
            variables = json.loads(variables)
        except ValueError:
            variables = None
    name = _clean(member.get("name")).strip()
    return {
        **({"name": name} if name else {}),
        **{key: value for key, value in _as_dict(variables).items() if not (name and key == "name")},
    }


def _contact_list(target: _Target, rows: tuple[dict[str, str], ...]) -> ContactList:
    name = _clean(target.details.get("name")).strip() or target.name
    return ContactList(
        cohort_name=f"{name[:MAX_SOURCE_NAME_LENGTH]} (from Mailgun)",
        cohort_description=f"Imported from the Mailgun {target.region.value.upper()} list {target.name}.",
        source=f'the Mailgun list "{name}"',
        rows=rows,
        empty_note="No subscribed members.",
    )


def _save_contacts(
    context: ImportContext,
    everyone: ContactList,
    lists: Sequence[ContactList],
    left_by_list: Sequence[tuple[_Target, Sequence[str]]],
    other_spellings: Sequence[str],
) -> SavedPage:
    # Someone can leave a list after the mailing list step read it, so their opt-out is stored with their person.
    categories = {target.position: _list_category(target.details, target.name) for target, left in left_by_list if left}
    result = import_categories(context.team_id, categories.values(), context.created_by_id, context.category_matches)
    opt_outs: dict[str, set[str]] = {}
    for target, left in left_by_list:
        category_id = result.ids_by_key.get(categories[target.position].key) if left else None
        if category_id:
            for email in left:
                opt_outs.setdefault(email, set()).add(category_id)
    saved = save_contact_lists(context, everyone, lists, other_spellings, opt_outs)
    return replace(saved, category_matches={**saved.category_matches, **result.matches})


def _missing_list(target: _Target) -> SavedPage:
    return SavedPage(
        imported=0,
        counts={"missing_lists": 1},
        warnings=(f"{target.name}: Mailgun couldn't find this list, so nothing imported from it. Import again.",),
    )


def _list_category(mailing_list: Mapping[str, Any], address: str) -> ImportedCategory:
    description = _clean(mailing_list.get("description"))
    return ImportedCategory(
        key=_category_key("mailgun_list_", address),
        name=(_clean(mailing_list.get("name")) or address.split("@", 1)[0] or address)[:128],
        description=f"Imported from a Mailgun mailing list. {description}".strip(),
        # A list's description is the sender's own note, so recipients don't see it.
        public_description="",
    )


def _save_list_members(context: ImportContext, target: _Target, items: list[dict[str, Any]], first: bool) -> SavedPage:
    category = _list_category(target.details, target.name)
    result = import_categories(context.team_id, [category], context.created_by_id, context.category_matches)
    left = {
        email: [result.ids_by_key[category.key]] if category.key in result.ids_by_key else []
        for item in items
        if item.get("subscribed") is not True and (email := exact_email(item.get("address")))
    }
    changed = import_opt_outs(context.team_id, left, context.created_by_id)
    members = int(target.details.get("members_count") or 0)
    counts: dict[str, int] = {
        "opted_out": changed,
        "already_opted_out": sum(1 for categories in left.values() if categories) - changed,
    }
    items_out: tuple[ImportItem, ...] = ()
    if first:
        counts |= {
            "created": result.created,
            "matched": result.matched,
            "already_present": result.already_present,
            "members": members,
        }
        unread = (
            ""
            if "contacts" in context.steps
            else " This import created no people from this list."
            " To send to this audience, use a cohort of people already in PostHog."
        )
        items_out = (
            ImportItem(
                label=target.name,
                status="created" if result.created else "skipped",
                url="/workflows/opt-outs",
                notes=(
                    f"Members on this list in Mailgun: {members}.{unread}",
                    "Sending to the list address, who can post to it, and where replies go don't carry over.",
                    *(("Uses a category you already had in PostHog.",) if result.matched else ()),
                ),
            ),
        )
    return SavedPage(imported=changed, counts=counts, items=items_out, category_matches=result.matches)


def _template_owner_targets(clients: Mapping[MailgunRegion, MailgunClient], all_versions: bool) -> list[_Target]:
    # A page holds every version's content until it saves, so pages are smaller when every version imports.
    params = {"limit": VERSIONED_TEMPLATE_PAGE_SIZE if all_versions else TEMPLATE_PAGE_SIZE}
    # An empty name sorts first, so account templates run before any domain's.
    account = [
        _Target(region=region, owner=owner, name="", path="/v4/templates", params=params)
        for region, client in clients.items()
        for owner in _owners(client)
    ]
    return [*account, *_domain_targets(clients, "templates", params)]


def _fetch_templates(
    clients: Mapping[MailgunRegion, MailgunClient], context: ImportContext, checkpoint: StepCheckpoint | None
) -> Iterator[ImportPage]:
    all_versions = context.settings.get(VERSIONS_SETTING) == ALL_VERSIONS
    yield from _read_targets(
        clients,
        _template_owner_targets(clients, all_versions),
        checkpoint,
        partial(_read_template_versions, all_versions=all_versions),
        partial(_save_templates, context),
        _missing_domain,
    )


def _read_template_versions(
    client: MailgunClient, target: _Target, items: list[dict[str, Any]], *, all_versions: bool
) -> list[dict[str, Any]]:
    # The list has no content, so each template costs more requests.
    templates: list[dict[str, Any]] = []
    for item in items:
        name = str(item.get("name") or "")
        path = f"{target.path}/{quoted(name)}"
        try:
            body = client.get(path, {"active": "yes"}, target.on_behalf_of)
            versions = client.versions(path, target.on_behalf_of)
            detail = _as_dict(body.get("template"))
            active = _as_dict(detail.get("version")) or None
            selected: list[dict[str, Any]] = [active] if active else []
            missing_versions: list[str] = []
            if all_versions:
                active_tag = active.get("tag") if active else None
                for version in versions:
                    if version.get("tag") and version.get("tag") != active_tag:
                        try:
                            selected.append(_read_version(client, path, version, target))
                        except MailgunNotFound:
                            missing_versions.append(str(version["tag"]))
            templates.append(
                {
                    **item,
                    **detail,
                    "selected": selected,
                    "version_tags": [v.get("tag") for v in versions],
                    "missing_versions": missing_versions,
                }
            )
        except MailgunNotFound:
            templates.append({**item, "missing": True})
    return templates


def _read_version(client: MailgunClient, path: str, version: dict[str, Any], target: _Target) -> dict[str, Any]:
    body = client.get(f"{path}/versions/{quoted(str(version['tag']))}", None, target.on_behalf_of)
    template = _as_dict(body.get("template"))
    detail = _as_dict(template.get("version")) or None
    return detail or version


_ENDS_IN_HASH = re.compile(r"-[0-9a-f]{10}$")


def _template_key(target: _Target, name: str, version_tag: str | None) -> str:
    """Stable across imports, so a rerun finds what it made. Mailgun names repeat across domains and regions and can
    hold characters a key can't, so a name or domain that lost characters also carries a hash of the original."""
    scope = [part for part in ("eu" if target.region == MailgunRegion.EU else "", target.owner, target.name) if part]
    key = "-".join(
        [
            *(_hashed_key_part(part) for part in scope),
            _hashed_key_part(name),
            *(["version", _hashed_key_part(version_tag)] if version_tag else []),
        ]
    )
    if scope or version_tag or _ENDS_IN_HASH.search(key):
        # Joined with dashes, a US template named eu-welcome and the EU welcome read the same, as do an account template
        # named after a domain key and that domain's template. So every key but a plain account name ends in a hash of the
        # whole identity, and a plain name that already ends like one gets one too.
        identity = json.dumps([target.region.value, target.owner, target.name, name, version_tag])
        key = f"{key}-{hashlib.sha256(identity.encode()).hexdigest()[:10]}"
    if len(key) <= TEMPLATE_KEY_MAX_LENGTH:
        return key
    # Cutting alone would give two keys that differ only at the end the same key, so the cut one ends in a hash.
    digest = hashlib.sha256(key.encode()).hexdigest()[:10]
    return f"{key[: TEMPLATE_KEY_MAX_LENGTH - len(digest) - 1]}-{digest}"


def _key_part(value: str) -> str:
    return _UNSAFE_IN_KEY.sub("-", value).strip("-")


def _hashed_key_part(value: str) -> str:
    safe = _key_part(value)
    if safe == value and len(safe) <= _MAX_KEY_NAME_LENGTH:
        return safe
    digest = hashlib.sha256(value.encode()).hexdigest()[:10]
    return f"{safe[:_MAX_KEY_NAME_LENGTH]}-{digest}".lstrip("-")


def _template_label(target: _Target, name: str, version_tag: str | None) -> str:
    place = target.name or ("EU account" if target.region == MailgunRegion.EU else "")
    suffix = f" (version {version_tag})" if version_tag else ""
    return f"{name} ({place}){suffix}"[:400] if place else f"{name}{suffix}"[:400]


@frozen
class _PendingTemplate:
    """A converted template waiting for the insert, and where its result goes in the page's items."""

    position: int
    label: str
    key: str
    fields: dict[str, Any]
    notes: tuple[str, ...]


def _save_templates(
    context: ImportContext, target: _Target, templates: list[dict[str, Any]], _first: bool
) -> SavedPage:
    senders = _senders(context.team_id)
    keys = [
        _template_key(target, _clean(template.get("name")), _version_suffix(template, version))
        for template in templates
        for version in template.get("selected", [])
    ]
    # A deleted template counts too: importing again must not bring back one someone deleted.
    taken = set(
        MessageTemplate.objects.filter(team_id=context.team_id, key__in=keys).values_list("key", flat=True)
    ) | code_email_keys(context.team_id, keys)
    items: list[ImportItem] = []
    pending: list[_PendingTemplate] = []
    counts: Counter[str] = Counter()
    for template in templates:
        name = _clean(template.get("name"))
        if template.get("missing"):
            counts["missing"] += 1
            items.append(ImportItem(label=name, status="failed", notes=("Mailgun couldn't find this template.",)))
            continue
        selected = template.get("selected", [])
        if not selected:
            counts["no_content"] += 1
            items.append(ImportItem(label=name, status="skipped", notes=("This template has no active version.",)))
            continue
        for version in selected:
            version_tag = _version_suffix(template, version)
            key = _template_key(target, name, version_tag)
            label = _template_label(target, name, version_tag)
            if key in taken:
                counts["already_present"] += 1
                items.append(
                    ImportItem(
                        label=label,
                        status="skipped",
                        notes=(
                            f"A template with the key {key} is already in PostHog, or was deleted there, so it stays as it is.",
                        ),
                    )
                )
                continue
            taken.add(key)
            converted = convert_version(version)
            if not converted.has_content:
                counts["no_content"] += 1
                items.append(
                    ImportItem(
                        label=label,
                        status="skipped",
                        notes=("This version has no HTML. If it's written in MJML, export the HTML from Mailgun.",),
                    )
                )
                continue
            email, sender_notes = _email_content(version, converted, senders, target)
            notes = (
                *converted.notes,
                *converted.send_notes,
                *sender_notes,
                *_other_versions_note(template, version),
                *_missing_versions_note(template, version),
            )
            description = " ".join(
                part for part in ("Imported from Mailgun.", _as_sentence(template.get("description")), *notes) if part
            )
            fields = {
                "name": label,
                "key": key,
                "description": description,
                "type": "email",
                "content": {"templating": "liquid", "email": email},
                "tags": [IMPORT_TAG],
            }
            pending.append(_PendingTemplate(position=len(items), label=label, key=key, fields=fields, notes=notes))
            items.append(ImportItem(label=label, status="created"))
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


def _version_suffix(template: dict[str, Any], version: dict[str, Any]) -> str | None:
    # The active version keeps the plain key, because that's what a send without a version gets.
    return None if version.get("active") or len(template.get("selected", [])) == 1 else _clean(version.get("tag"))


def _other_versions_note(template: dict[str, Any], version: dict[str, Any]) -> tuple[str, ...]:
    tags = [_clean(tag) for tag in template.get("version_tags") or [] if tag]
    others = [tag for tag in tags if tag != version.get("tag")]
    if not others or len(template.get("selected", [])) > 1:
        return ()
    shown = ", ".join(others[:_MAX_NOTED_ITEMS])
    more = f" and {len(others) - _MAX_NOTED_ITEMS} more" if len(others) > _MAX_NOTED_ITEMS else ""
    return (f"PostHog imported the active version, {version.get('tag')}. Still in Mailgun: {shown}{more}.",)


def _missing_versions_note(template: dict[str, Any], version: dict[str, Any]) -> tuple[str, ...]:
    missing = template.get("missing_versions") or []
    selected = template.get("selected") or []
    if not missing or version is not selected[0]:
        return ()
    shown = ", ".join(_clean(tag) for tag in missing[:_MAX_NOTED_ITEMS])
    more = f" and {len(missing) - _MAX_NOTED_ITEMS} more" if len(missing) > _MAX_NOTED_ITEMS else ""
    return (f"Mailgun couldn't find the versions {shown}{more}, so they didn't import. Import again.",)


def _senders(team_id: int) -> dict[str, IntegrationRecord]:
    return {
        str(sender.config.get("email", "")).lower(): sender
        for sender in IntegrationManager.email.credentials.list(team_id)
    }


def _email_content(
    version: Mapping[str, Any], converted: ConvertedVersion, senders: Mapping[str, IntegrationRecord], target: _Target
) -> tuple[dict[str, Any], tuple[str, ...]]:
    email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
    headers = _as_dict(version.get("headers"))
    by_name = {str(key).lower(): value for key, value in headers.items()}
    if reply_to := by_name.get("reply-to"):
        email["replyTo"] = literal_liquid(_clean(reply_to))
    display_name, address = parseaddr(_clean(by_name.get("from")))
    if not address:
        fallback = f"postmaster@{target.name}" if target.name else "postmaster at your sending domain"
        return email, (f"This template has no From header, so Mailgun sent it from {fallback}. Choose a sender.",)
    return email, apply_sender(email, display_name, address, senders)


def _fetch_domains(
    clients: Mapping[MailgunRegion, MailgunClient],
    context: ImportContext,
    checkpoint: StepCheckpoint | None,
    save: Callable[[ImportContext, _Target, dict[str, Any], dict[str, Any]], SavedPage],
) -> Iterator[ImportPage]:
    empty_regions = []
    targets: list[_Target] = []
    for region, client in clients.items():
        region_targets = _domain_targets({region: client}, "")
        targets.extend(region_targets)
        if not region_targets:
            empty_regions.append(region)
    if empty_regions and not checkpoint:
        warnings = tuple(
            f"Mailgun has no domains in the {region.value.upper()} region for this key. If your domains are in the "
            "other region, import again and choose it."
            for region in empty_regions
        )
        first = sorted(targets, key=lambda target: target.position)[0] if targets else None
        yield ImportPage(
            processed=0,
            save=lambda: SavedPage(imported=0, warnings=warnings),
            checkpoint=_position(first) if first else None,
        )
    remaining, _ = _remaining_targets(targets, checkpoint)
    if not remaining:
        if not empty_regions or checkpoint:
            yield ImportPage(processed=0, save=lambda: SavedPage(imported=0))
        return
    for index, target in enumerate(remaining):
        following = remaining[index + 1] if index + 1 < len(remaining) else None
        client = clients[target.region]
        try:
            detail = client.get(f"/v4/domains/{quoted(target.name)}", None, target.on_behalf_of)
        except MailgunNotFound:
            yield ImportPage(
                processed=1,
                save=partial(_missing_domain, target),
                checkpoint=_position(following) if following else None,
            )
            continue
        tracking = _read_tracking(client, target)
        yield ImportPage(
            processed=1,
            save=partial(save, context, target, detail, tracking),
            checkpoint=_position(following) if following else None,
        )


def _read_tracking(client: MailgunClient, target: _Target) -> dict[str, Any]:
    try:
        body = client.get(f"/v3/domains/{quoted(target.name)}/tracking", None, target.on_behalf_of)
    except MailgunNotFound:
        return {}
    tracking = body.get("tracking")
    return tracking if isinstance(tracking, dict) else {}


def _save_domain(
    context: ImportContext, target: _Target, detail: dict[str, Any], tracking: dict[str, Any]
) -> SavedPage:
    domain = _as_dict(detail.get("domain")) or target.details
    senders = senders_by_domain(context.team_id).get(target.name.lower(), [])
    ready = any(sender.config.get("verified") for sender in senders)
    is_sandbox = domain.get("type") == "sandbox"
    notes: list[str] = []
    if is_sandbox:
        notes.append(SANDBOX_NOTE)
    elif not ready:
        notes.append(
            "Waiting for DNS. Check the records on this domain's page."
            if senders
            else "Add this domain in PostHog to get its DNS records."
        )
    records = _dns_records(detail)
    if _uses_mail_from_label(records, MAIL_FROM_DEFAULT):
        notes.append(
            f"Mailgun already uses the {MAIL_FROM_DEFAULT} subdomain here. Choose a different MAIL FROM subdomain in "
            "PostHog, or both tools will share one MX record and one of them will break."
        )
    counts = {"sandbox" if is_sandbox else "ready" if ready else "needs_setup": 1}
    return SavedPage(
        imported=0,
        counts=counts,
        items=(
            ImportItem(
                label=target.name,
                status="listed",
                url=sender_url(senders),
                notes=(*notes, *_domain_notes(target, domain, records, tracking)),
            ),
        ),
    )


def _save_domain_setup(
    context: ImportContext, target: _Target, detail: dict[str, Any], tracking: dict[str, Any]
) -> SavedPage:
    domain = _as_dict(detail.get("domain")) or target.details
    records = _dns_records(detail)
    notes = _domain_notes(target, domain, records, tracking)
    if domain.get("type") == "sandbox":
        return SavedPage(
            imported=0,
            counts={"sandbox": 1},
            items=(ImportItem(label=target.name, status="listed", notes=(SANDBOX_NOTE, *notes)),),
        )
    return save_domain_setup(
        context,
        [
            ProviderDomain(
                name=target.name,
                verified=_is_active(domain),
                left_out_note="Mailgun has disabled this domain, so it wasn't added." if _is_disabled(domain) else "",
                record_labels=frozenset(
                    record_label(str(record.get("name") or ""), target.name)
                    for record in records
                    if isinstance(record, dict)
                ),
                notes=notes,
            )
        ],
        "Mailgun",
    )


def _is_active(domain: Mapping[str, Any]) -> bool:
    return domain.get("state") == "active" and domain.get("type") != "sandbox" and not _is_disabled(domain)


def _is_disabled(domain: Mapping[str, Any]) -> bool:
    return bool(domain.get("is_disabled")) or isinstance(domain.get("disabled"), dict)


def _dns_records(detail: dict[str, Any]) -> list[Any]:
    return [*(detail.get("sending_dns_records") or []), *(detail.get("receiving_dns_records") or [])]


def _domain_notes(
    target: _Target, domain: Mapping[str, Any], records: list[Any], tracking: dict[str, Any]
) -> tuple[str, ...]:
    notes = [f"Mailgun region: {target.region.value.upper()}."]
    if _is_disabled(domain):
        notes.append("Mailgun has disabled this domain.")
    if domain.get("state") and domain.get("state") != "active":
        notes.append(f"Mailgun lists this domain as {_clean(domain.get('state'))}.")
    if target.owner:
        notes.append(f"It belongs to the Mailgun subaccount {target.owner}.")
    if described := _describe_records(records):
        notes.append(f"Mailgun DNS records to remove after you move: {described}.")
    if _adds_unsubscribe_footer(tracking):
        notes.append(
            "Mailgun adds an unsubscribe footer to mail from this domain. PostHog doesn't, so add an unsubscribe link "
            "to its marketing templates."
        )
    return tuple(notes)


def _uses_mail_from_label(records: list[Any], label: str) -> bool:
    return any(
        isinstance(record, dict)
        and str(record.get("record_type", "")).upper() == "MX"
        and str(record.get("name", "")).split(".")[0].lower() == label
        for record in records
    )


def _describe_records(records: list[Any]) -> str:
    return "; ".join(
        f"{_clean(record.get('record_type'))} {_clean(record.get('name') or '(domain)')}"
        for record in records
        if isinstance(record, dict)
    )


def _adds_unsubscribe_footer(tracking: dict[str, Any]) -> bool:
    unsubscribe = tracking.get("unsubscribe")
    if not isinstance(unsubscribe, dict) or not unsubscribe.get("active"):
        return False
    return any(unsubscribe.get(footer) not in (None, "", "off") for footer in ("html_footer", "text_footer"))
