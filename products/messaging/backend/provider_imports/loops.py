"""Imports mailing lists, transactional emails and campaign emails from Loops, and says what stays behind.

Loops has no read-only key, so the run keeps the key only until it ends, and a new import asks for it again. The API
reads a contact only by email address or user id and can't list them, so contacts, their unsubscribes and the
suppression list come over as a CSV export from Loops instead.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import partial
from typing import Any
from urllib.parse import quote

from posthog.dataclasses import frozen
from posthog.integrations import IntegrationManager, IntegrationRecord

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
    SavedPage,
    StepCheckpoint,
    UnknownImportStep,
)
from products.messaging.backend.provider_imports.liquid_text import literal_liquid
from products.messaging.backend.provider_imports.loops_templates import ConvertedEmail, EmailKind, convert_email
from products.messaging.backend.services.imported_data import (
    ImportedCategory,
    code_email_keys,
    import_categories,
    taken_template_keys,
)
from products.messaging.backend.services.loops_client import (
    LoopsAPIError,
    LoopsClient,
    LoopsKeyRejected,
    LoopsRateLimited,
)
from products.messaging.backend.services.message_templates import create_template, with_editor_design

CREDENTIAL_CHECK_TIMEOUT_SECONDS = 10
MISSING_KEY_MESSAGE = "Enter your Loops API key. PostHog doesn't keep it between imports."
EXPIRED_KEY_MESSAGE = "PostHog deleted the Loops API key when this import ended. Start a new import."
INVALID_KEY_MESSAGE = (
    "Loops rejected this API key. Check that you copied all of it and that it's still listed on your Loops API "
    "settings page."
)
RATE_LIMITED_MESSAGE = "Loops kept asking PostHog to slow down. Import again later."
# Loops answers 401 on its email endpoints both for a bad key and for a team without the content API turned on.
CONTENT_REFUSED_MESSAGE = (
    "Loops won't share your emails with this key. Check that the content API is turned on for your Loops team and that "
    "the key is still active, then import again."
)
EMAIL_STEPS = ("transactional", "campaigns")
_MAX_NAMED_LISTS = 5
LIST_KEY_PREFIX = "loops_"
# Sending by key caps it at 256 characters, the longest tag value SES takes.
TEMPLATE_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,256}")
IMPORT_TAG = "imported-from-loops"
# Loops answers 409 for an email built in MJML, which it can't return as LMX.
MJML_STATUS = 409


class LoopsImportProvider(ImportProvider):
    key = ImportProviderKey.LOOPS.value
    label = ImportProviderKey.LOOPS.label
    retains_credentials = False
    resumes_after_failure = True
    api_key_label = "Loops API key"
    api_key_help = (
        "Loops has no read-only keys. PostHog only reads from your account, deletes the key as soon as the import "
        "ends, and asks for it again next time. Delete the key in Loops afterward if you'd like."
    )
    api_key_url = "https://app.loops.so/settings?page=api"
    not_imported = (
        "Loops doesn't share contacts, unsubscribes, the suppression list, loops, audience segments or sending "
        "domains through its API, so those stay in Loops. Export contacts as a CSV file to bring them over."
    )
    next_steps = (
        "Export your audience from Loops as a CSV file. Upload it to a cohort to create your people, and upload "
        "the unsubscribed contacts on the opt-outs page so they don't get marketing email.",
        "Add your sending domain in PostHog and publish its DNS records. Leave your Loops records in place while you "
        "move, because both tools can sign mail for one domain.",
        "Open each template with notes and fix what they mention, then send yourself a test.",
        "Make a template transactional and change your app to send it through PostHog, by the template's key, which "
        "is its Loops transactional ID. Pass the same data variables as variables. Start with a low-risk email and "
        "move the rest one at a time.",
        "Rebuild each loop as a workflow in PostHog, using the imported templates.",
        "Once nothing sends through Loops, remove its DNS records and delete the API key you created for this import.",
    )
    steps = (
        ImportStepSpec(
            key="mailing_lists",
            label="Mailing lists",
            description="Creates a marketing message category for each public Loops mailing list.",
            count_labels=(
                ("created", "New categories"),
                ("matched", "Matched an existing category"),
                ("already_present", "Already in PostHog, left as they are"),
                ("private", "Private lists, left in Loops"),
            ),
        ),
        ImportStepSpec(
            key="transactional",
            label="Transactional emails",
            description=(
                "Copies each transactional email into your PostHog library with its Loops ID as the key, and notes "
                "anything to review. Templates you already have here stay as they are. Loops shares about 30 emails "
                "a minute."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("not_imported", "Couldn't be imported"),
            ),
        ),
        ImportStepSpec(
            key="campaigns",
            label="Campaign emails",
            description=(
                "Copies the email of each campaign into your PostHog library as a template, so you can send it as a "
                "broadcast. Loops shares about 30 emails a minute."
            ),
            count_labels=(
                ("created", "New templates"),
                ("needs_review", "New templates to review"),
                ("already_present", "Already in PostHog, left as they are"),
                ("not_imported", "Couldn't be imported"),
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
        client = LoopsClient(api_key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0, key_check=True)
        with _translated_errors():
            client.check_access()
        return ImportCredentials(api_key=api_key)

    def check_step_access(self, team_id: int, credentials: ImportCredentials, steps: list[str]) -> None:
        if not any(step in EMAIL_STEPS for step in steps):
            return
        client = LoopsClient(
            credentials.api_key, timeout=CREDENTIAL_CHECK_TIMEOUT_SECONDS, max_rate_limit_waits=0, key_check=True
        )
        with _translated_errors(), _content_refusal():
            client.check_content_access()

    def run_step(self, step: str, context: ImportContext, checkpoint: StepCheckpoint | None) -> Iterator[ImportPage]:
        if not context.api_key:
            raise ImportCredentialsMissing(EXPIRED_KEY_MESSAGE)
        client = LoopsClient(context.api_key)
        with _translated_errors():
            match step:
                case "mailing_lists":
                    yield _fetch_lists(client, context)
                case "transactional":
                    with _content_refusal():
                        yield from _fetch_emails(client, context, checkpoint, "transactional")
                case "campaigns":
                    with _content_refusal():
                        yield from _fetch_emails(client, context, checkpoint, "campaign")
                case _:
                    raise UnknownImportStep(f"Loops has no import step named {step}.")


@contextmanager
def _translated_errors() -> Iterator[None]:
    try:
        yield
    except LoopsKeyRejected as e:
        raise ImportCredentialsInvalid(INVALID_KEY_MESSAGE) from e
    except LoopsRateLimited as e:
        raise ImportProviderUnavailable(RATE_LIMITED_MESSAGE) from e
    except LoopsAPIError as e:
        raise ImportProviderUnavailable(str(e)) from e


@contextmanager
def _content_refusal() -> Iterator[None]:
    try:
        yield
    except LoopsKeyRejected as e:
        raise ImportCredentialsInvalid(CONTENT_REFUSED_MESSAGE) from e


def _path_part(value: object) -> str:
    # Loops ids go into request paths, so `/` and a bare `.` or `..` must not move the request to another endpoint.
    part = quote(str(value), safe="")
    return part.replace(".", "%2E") if part in {".", ".."} else part


def _fetch_lists(client: LoopsClient, context: ImportContext) -> ImportPage:
    body = client.get("/v1/lists")
    lists = [row for row in body if isinstance(row, dict) and row.get("id")] if isinstance(body, list) else []
    return ImportPage(processed=len(lists), save=partial(_save_lists, context, lists))


def _save_lists(context: ImportContext, lists: list[dict[str, Any]]) -> SavedPage:
    # The PostHog preferences page lists every category, so a list not marked public would show to every recipient.
    private = [row for row in lists if row.get("isPublic") is not True]
    categories = [
        ImportedCategory(
            key=f"{LIST_KEY_PREFIX}{row['id']}"[:64],
            name=str(row.get("name") or row["id"])[:128],
            description=str(row.get("description") or ""),
        )
        for row in lists
        if row.get("isPublic") is True
    ]
    result = import_categories(context.team_id, categories, context.created_by_id, context.category_matches)
    names = [str(row.get("name") or row["id"]) for row in private]
    private_names = ", ".join(names[:_MAX_NAMED_LISTS]) + (
        f" and {len(names) - _MAX_NAMED_LISTS} more" if len(names) > _MAX_NAMED_LISTS else ""
    )
    return SavedPage(
        imported=result.created,
        category_matches=result.matches,
        counts={
            "created": result.created,
            "matched": result.matched,
            "already_present": result.already_present,
            "private": len(private),
        },
        warnings=(
            (
                f"Private in Loops, so not imported: {private_names}. PostHog shows every category on the "
                "preferences page, so create one yourself if your recipients may see it.",
            )
            if private
            else ()
        ),
    )


@frozen
class _Email:
    """One Loops transactional email or campaign, with its content, or why PostHog didn't read it."""

    source: dict[str, Any]
    message: dict[str, Any] | None
    # Set whenever `message` is None.
    problem: str = ""


def _fetch_emails(
    client: LoopsClient, context: ImportContext, checkpoint: StepCheckpoint | None, kind: EmailKind
) -> Iterator[ImportPage]:
    path = "/v1/transactional-emails" if kind == "transactional" else "/v1/campaigns"
    cursor = str(checkpoint["after"]) if checkpoint and checkpoint.get("after") else None
    for page in client.pages(path, cursor):
        sources = [row for row in page.data if row.get("id")]
        # A retried page reads only the emails it didn't save before.
        taken = taken_template_keys(context.team_id, [_template_key(row, kind) for row in sources])
        emails = [
            _Email(source=row, message=None, problem="PostHog already has a template with this key.")
            if _template_key(row, kind) in taken
            else _read_email(client, row, kind)
            for row in sources
        ]
        yield ImportPage(
            processed=len(page.data),
            save=partial(_save_emails, context, emails, kind),
            checkpoint={"after": page.next_cursor} if page.next_cursor else None,
        )


def _message_id(source: dict[str, Any], kind: EmailKind) -> str | None:
    if kind == "campaign":
        value = source.get("emailMessageId")
    else:
        value = source.get("publishedEmailMessageId") or source.get("draftEmailMessageId")
    return str(value) if value else None


def _read_email(client: LoopsClient, source: dict[str, Any], kind: EmailKind) -> _Email:
    message_id = _message_id(source, kind)
    if message_id is None:
        return _Email(source=source, message=None, problem="This email has no content in Loops yet.")
    try:
        message = client.get(f"/v1/email-messages/{_path_part(message_id)}")
    except LoopsKeyRejected:
        raise
    except LoopsAPIError as e:
        if e.status_code == MJML_STATUS:
            return _Email(
                source=source,
                message=None,
                problem="Loops can't share this email, for example when it's written in MJML. Copy it from Loops by "
                "hand.",
            )
        if e.status_code == 404:
            return _Email(source=source, message=None, problem="Loops deleted this email's content.")
        if e.status_code == 400:
            return _Email(
                source=source,
                message=None,
                problem="Loops refused to share this email. Its docs say this happens when the email's ID is wrong or "
                "your Loops team has no sending domain. Check your sending domain in Loops and import again, or copy "
                "the email by hand.",
            )
        raise
    if not isinstance(message, dict):
        return _Email(source=source, message=None, problem="Loops sent content PostHog couldn't read.")
    return _Email(source=source, message=message)


def _template_key(source: dict[str, Any], kind: EmailKind) -> str:
    source_id = str(source.get("id") or "")
    if kind == "transactional" and TEMPLATE_KEY_PATTERN.fullmatch(source_id):
        return source_id
    return f"loops-{kind}-{source_id}"[:256]


def _save_emails(context: ImportContext, emails: list[_Email], kind: EmailKind) -> SavedPage:
    keys = [_template_key(email.source, kind) for email in emails]
    # Held until the page commits, so a send can't add a code email key between this check and the creates below.
    lock_team_keys(context.team_id)
    code_keys = code_email_keys(context.team_id, keys)
    taken = taken_template_keys(context.team_id, keys)
    senders = _senders(context.team_id)
    items: list[ImportItem] = []
    counts: Counter[str] = Counter()
    for email in emails:
        key = _template_key(email.source, kind)
        name = str(email.source.get("name") or key)[:400]
        if key in taken:
            counts["already_present"] += 1
            items.append(
                ImportItem(
                    label=name,
                    status="skipped",
                    notes=(
                        f"Your app already sends email under the key {key}, so this email wasn't imported."
                        if key in code_keys
                        else f"A template with the key {key} is already in PostHog, or was deleted there, so it "
                        "stays as it is.",
                    ),
                )
            )
            continue
        if email.message is None:
            counts["not_imported"] += 1
            items.append(ImportItem(label=name, status="failed", notes=(email.problem,)))
            continue
        taken.add(key)
        converted = convert_email(email.message, kind)
        content, sender_notes = _email_content(email.message, converted, senders)
        notes = (*_status_notes(email, kind), *converted.notes, *sender_notes)
        created = create_template(
            context.team_id,
            context.created_by_id,
            {
                "name": name,
                "key": key,
                "description": " ".join(("Imported from Loops.", *notes)),
                "type": "email",
                "content": {"templating": "liquid", "email": content},
                # Loops doesn't say which emails carry reset links or login codes, so every transactional email keeps
                # its sent content out of the message history until someone turns this off.
                "sensitive": kind == "transactional",
                "tags": [IMPORT_TAG],
            },
        )
        counts["needs_review" if notes else "created"] += 1
        items.append(
            ImportItem(label=name, status="created", url=f"/workflows/library/templates/{created.id}", notes=notes)
        )
    return SavedPage(imported=counts["created"] + counts["needs_review"], counts=dict(counts), items=tuple(items))


def _status_notes(email: _Email, kind: EmailKind) -> tuple[str, ...]:
    if kind == "campaign":
        status = str(email.source.get("status") or "")
        return (f"This campaign's status in Loops is {status.lower()}.",) if status and status != "Sent" else ()
    if not email.source.get("publishedEmailMessageId"):
        return ("This email isn't published in Loops. PostHog imported its current draft.",)
    return ()


def _senders(team_id: int) -> list[IntegrationRecord]:
    return list(IntegrationManager.email.credentials.list(team_id))


def _email_content(
    message: dict[str, Any], converted: ConvertedEmail, senders: list[IntegrationRecord]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    email: dict[str, Any] = with_editor_design({"subject": converted.subject, "html": converted.html})
    if converted.preview_text:
        # The send puts the preheader into the HTML as it is.
        email["preheader"] = converted.preview_text.replace("<", "&lt;")
    reply_to = str(message.get("replyToEmail") or "").strip()
    notes: list[str] = []
    if reply_to and "{" not in reply_to:
        email["replyTo"] = literal_liquid(reply_to)
    elif reply_to:
        notes.append("The reply-to address in Loops uses a variable. Set it here.")
    if not converted.subject.strip():
        notes.append("Loops has no subject for this email. Add one before you send it.")
    # Loops stores only the part of the address before the @, and its sending domain isn't shared.
    local_part = str(message.get("fromEmail") or "").strip().lower()
    sender = _sender_for_local_part(local_part, senders)
    if sender is None:
        shown = f"the address {local_part} on your domain" if local_part and "{" not in local_part else "your domain"
        notes.append(f"In Loops, this sends from {shown}. Choose a PostHog sender before you send it.")
    else:
        email["from"] = {
            "integrationId": sender.id,
            "email": literal_liquid(str(sender.config.get("email") or "")),
            "name": literal_liquid(str(message.get("fromName") or sender.config.get("name") or "")),
        }
        notes.append(
            f"PostHog picked the sender {sender.config.get('email')}, because it starts with {local_part}. Loops doesn't "
            "share its sending domain, so check that it's the right one."
        )
        if not sender.config.get("verified"):
            notes.append(f"{sender.config.get('email')} isn't verified in PostHog yet, so this can't send until it is.")
    return email, tuple(notes)


def _sender_for_local_part(local_part: str, senders: list[IntegrationRecord]) -> IntegrationRecord | None:
    """The one PostHog sender whose address starts with this local part. With several, the person picks."""
    if not local_part:
        return None
    matches = [
        sender for sender in senders if str(sender.config.get("email") or "").lower().partition("@")[0] == local_part
    ]
    return matches[0] if len(matches) == 1 else None
