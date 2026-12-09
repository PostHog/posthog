"""Mailgun route deliveries for the conversations email channels.

Ingress verifies the signature in the form and flattens the delivery before anything here runs,
so no HTTP is left in this module: it answers which region owns a delivery, and it accepts the
deliveries this region owns. The readers keep reading the form under the two names an
`HttpRequest` gave it, through the `MailgunRequest` adapter below, so the parsing is the same
code it has always been.

Attachments are read and stored inside the request. An `UploadedFile` is backed by the request
stream or by a temporary file, so it does not survive the response and cannot be handed to a task.
"""

import re
import json
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any, cast
from urllib.parse import urlparse

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import UploadedFile
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Lower
from django.utils import timezone

import requests
import structlog
import posthoganalytics
from free_email_domains import whitelist as free_email_domains_list
from requests import RequestException

from posthog.dataclasses import frozen
from posthog.ingress.contracts import DeliveryOwnership, WebhookDelivery
from posthog.ingress.dispatch.database import bounded_statement_timeout
from posthog.ingress.mailgun.provider import FILES_KEY
from posthog.models.comment import Comment
from posthog.models.organization import OrganizationMembership
from posthog.models.team import Team
from posthog.models.user import User
from posthog.regions import PRIMARY_REGION_DOMAIN, SECONDARY_REGION_DOMAIN

from products.conversations.backend.models import (
    Channel,
    EmailChannel,
    EmailChannelConnectionStatus,
    EmailChannelKind,
    EmailMessageMapping,
    EmailThreadMessageDirection,
    Status,
)
from products.conversations.backend.models.ticket import Ticket
from products.conversations.backend.services.attachments import (
    resolve_attachment_content_type,
    sanitize_attachment_filename,
    save_file_to_uploaded_media,
)
from products.conversations.backend.services.email_channel_setup import (
    FORWARDING_CHALLENGE_HEADER,
    FORWARDING_CHALLENGE_MARKER,
    ForwardingChallengeResult,
    capture_google_forwarding_confirmation,
    process_forwarding_challenges,
)
from products.conversations.backend.services.email_links import recover_links_from_html
from products.conversations.backend.services.email_thread_ingestion import (
    EmailAddress,
    ParsedEmail,
    ingest_customer_email,
)

logger = structlog.get_logger(__name__)

INBOUND_TOKEN_PATTERN = re.compile(r"^team-([a-f0-9]+)@")
OUTBOUND_CAPTURE_LOCAL_PART = "sent"
_VIA_SUFFIX_RE = re.compile(r"\s+via\s+.+$", re.IGNORECASE)
_BASIC_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_SINGLE_ANGLE_ADDRESS_RE = re.compile(r"(?P<name>[^<>@\r\n]*)<(?P<email>[^<>@\s]+@[^<>@\s]+)>")
_FOLDED_FROM_BREAK_RE = re.compile(r"\r\n(?=[ \t])")
_DECODED_DISPLAY_FORBIDDEN_CHARS = frozenset('@;:\\"()<>')
_MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")
_FORWARDING_CHALLENGE_RE = re.compile(rf"{re.escape(FORWARDING_CHALLENGE_MARKER)}(?P<token>[A-Za-z0-9_.:-]{{1,1000}})")
_DKIM_SIGNATURE_TEXT_RE = re.compile(r"[\x20-\x7e\t\r\n]*")
_DKIM_TAG_NAMES = frozenset({"v", "a", "b", "bh", "c", "d", "h", "i", "l", "q", "s", "t", "x", "z"})
_FORWARDED_HEADER_RE = re.compile(
    r"^\*?(?P<key>From|Sent|Date|To|Cc|Subject|Reply-To)\*?[ \t]*:\*?[ \t]*(?P<value>.*)$", re.IGNORECASE
)
# A quote, reply header or divider above the marker puts the forward inside mail someone else wrote.
_QUOTED_MAIL_LINE_RE = re.compile(r"^(?:>|_{8,}|-{2,}[^-\n]+-{2,})|\bwrote:$", re.IGNORECASE)
# Outlook's `-----Original Message-----` and underscore rule also head plain replies, so they are left out.
_FORWARD_MARKER_RE = re.compile(
    r"^(?:[ \t]*-{2,}[ \t]*Forwarded message[ \t]*-{2,}|>?[ \t]*Begin forwarded message:)[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)
_MAILBOX_PROVIDER_DOMAINS = frozenset(free_email_domains_list) | {
    "proton.me",
    "pm.me",
    "protonmail.ch",
    "hey.com",
    "tutanota.com",
    "tuta.io",
    "tuta.com",
}
_FORWARD_SUBJECT_PREFIX_RE = re.compile(r"^\s*(?:fwd?\s*:\s*)+", re.IGNORECASE)
# parseaddr recurses on nested parentheses, so the cap also keeps a hostile From below the recursion limit.
MAX_FORWARDED_FROM_LENGTH = 512
# The webhook From is sender-controlled too, so bound it before either email parser runs.
MAX_WEBHOOK_FROM_LENGTH = 512
MAX_FORWARDED_HEADER_LINES = 30
MAX_FORWARDED_EMAIL_CONTEXT_LENGTH = 4_000
FORWARD_ATTRIBUTION_FLAG = "product-support-forwarded-email-requester"
MAX_EMAIL_ADDRESS_LENGTH = 254
MAX_EMAIL_BODY_LENGTH = 50_000
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024  # 10 MB per file
MAX_ATTACHMENTS = 20
# Sender-controlled To/Cc headers can list far more addresses than a real thread carries, and each
# one becomes a per-recipient participant upsert. Cap the count so one message can't fan out into
# an unbounded batch of queries under the held thread lock.
MAX_RECIPIENTS = 100
MAX_FORWARDING_CHALLENGE_TOKENS = 10
# Every value here has to mean "a machine wrote this", not "do not auto-reply to this". The two
# claims look alike and only the first one identifies a loop. RFC 3834 marks any Auto-Submitted
# value but "no" as machine-generated. Of the pre-RFC Precedence values only "auto_reply" makes
# the same claim: "bulk", "junk" and "list" all ride on a person's message when a mailing list
# relays it, so treating them as machine-generated would drop real mail a customer sent.
AUTO_SUBMITTED_HUMAN_VALUE = "no"
AUTORESPONDER_PRECEDENCE_VALUES = frozenset({"auto_reply"})
AUTORESPONDER_HEADERS = ("X-Autoreply", "X-Autorespond")
# The sender controls the Date header, so a far-future value would latch a thread's last_message_at
# and freeze its preview. Reject dates beyond a small clock-skew allowance and fall back to the
# authenticated webhook timestamp (or now) instead.
MAX_SENT_AT_CLOCK_SKEW = timedelta(minutes=5)

# The channel lookups run inside the request, before dispatch, so they draw on the delivery's
# wall-clock budget.
_CHANNEL_LOOKUP_TIMEOUT_MS = 800
SENDER_STATUS_PATH = "/api/conversations/v1/email/sender-status"
# The same window the endpoint allowed the cross-region sender lookup before it moved to ingress.
_SENDER_STATUS_TIMEOUT_SECONDS = 10
# The other region holds an active channel for this sender.
SENDER_STATUS_ACTIVE = 204
# It does not.
SENDER_STATUS_ABSENT = 404
# A region that does not serve the sender-status route yet answers Django's own 404 to it, so the
# absent answer needs a body to be told apart from that miss.
SENDER_STATUS_ABSENT_BODY = {"sender_active": False}


class MailgunSenderProbeError(Exception):
    """The other region could not say whether it also holds an active channel for the sender.

    Raising costs the delivery its receipt, so Mailgun redelivers and the question is asked again.
    Ingesting on an unanswered question is the failure this check exists to prevent.
    """


class MailgunRequest:
    """One verified route delivery, in the shape the readers below already read it.

    Every reader took an `HttpRequest` and read `request.POST` and `request.FILES` before these
    routes moved onto ingress. The fields are the same fields, so they keep those two names and
    the readers keep their bodies. The attachments arrive under the provider's reserved `_files`
    key, which is also where the provider applies the file cap.

    This exists only so the readers that predate ingress did not have to be rewritten. New code
    reads `delivery.payload` directly, which is the contract ingress actually defines.
    """

    def __init__(self, delivery: WebhookDelivery) -> None:
        payload: Mapping[str, Any] = delivery.payload
        self.POST: dict[str, str] = {name: value for name, value in payload.items() if isinstance(value, str)}
        self.FILES: dict[str, UploadedFile] = payload.get(FILES_KEY) or {}


def _extract_inbound_token(recipient: str) -> str | None:
    match = INBOUND_TOKEN_PATTERN.match(recipient)
    return match.group(1) if match else None


def _find_thread_ticket(
    team_id: int,
    in_reply_to: str | None,
    references: tuple[str, ...],
) -> Ticket | None:
    """Look up an existing ticket via email threading headers."""
    # Try In-Reply-To first (most specific)
    if in_reply_to:
        mapping = (
            EmailMessageMapping.objects.filter(
                message_id=in_reply_to,
                team_id=team_id,
            )
            .defer("full_body_plain")
            .select_related("ticket")
            .first()
        )
        if mapping:
            return mapping.ticket

    # Fall back to References (newest last)
    if references:
        mapping_by_id = {
            m.message_id: m
            for m in EmailMessageMapping.objects.filter(
                message_id__in=references,
                team_id=team_id,
            )
            .defer("full_body_plain")
            .select_related("ticket")
        }
        for ref_id in reversed(references):
            if ref_id in mapping_by_id:
                return mapping_by_id[ref_id].ticket

    return None


def _extract_attachments(uploaded_files: tuple[UploadedFile, ...], team: Team) -> list[dict[str, Any]]:
    """Persist files from the Mailgun webhook within the configured limits."""
    attachments: list[dict[str, Any]] = []
    for uploaded_file in uploaded_files:
        if uploaded_file.size is not None and uploaded_file.size > MAX_ATTACHMENT_SIZE:
            logger.warning(
                "email_inbound_attachment_too_large",
                team_id=team.id,
                file_name=uploaded_file.name,
                size=uploaded_file.size,
            )
            continue

        file_bytes = uploaded_file.read()
        safe_name = sanitize_attachment_filename(uploaded_file.name)
        content_type = resolve_attachment_content_type(file_bytes, uploaded_file.content_type or "")
        if content_type is None:
            logger.warning("email_inbound_attachment_invalid_image", team_id=team.id, file_name=safe_name)
            continue
        url = save_file_to_uploaded_media(team, safe_name, content_type, file_bytes, validate_images=False)
        if url:
            attachments.append(
                {
                    "url": url,
                    "name": safe_name,
                    "content_type": content_type,
                    "size": uploaded_file.size,
                }
            )
    return attachments


def _build_content_with_attachments(text: str, attachments: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    """Merge plain text and attachments into content + rich_content."""
    if not attachments:
        return text, None

    image_md_parts: list[str] = []
    file_md_parts: list[str] = []
    rich_nodes: list[dict[str, Any]] = []

    if text:
        rich_nodes.append({"type": "paragraph", "content": [{"type": "text", "text": text}]})

    for att in attachments:
        ct = att.get("content_type", "")
        name = att.get("name", "attachment")
        url = att["url"]

        if ct.startswith("image/"):
            image_md_parts.append(f"![{name}]({url})")
            rich_nodes.append({"type": "image", "attrs": {"src": url, "alt": name}})
        else:
            file_md_parts.append(f"[{name}]({url})")
            rich_nodes.append(
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": name,
                            "marks": [{"type": "link", "attrs": {"href": url}}],
                        }
                    ],
                }
            )

    parts = [text] if text else []
    if image_md_parts:
        parts.append("\n".join(image_md_parts))
    if file_md_parts:
        parts.append("\n".join(file_md_parts))
    content = "\n\n".join(parts)

    rich_content: dict[str, Any] = {"type": "doc", "content": rich_nodes}
    return content, rich_content


def _is_plausible_email(addr: str) -> bool:
    """Reject obviously malformed addresses before trusting a recovery header."""
    return len(addr) <= MAX_EMAIL_ADDRESS_LENGTH and bool(_BASIC_EMAIL_RE.match(addr))


def _recover_dmarc_rewritten_sender(
    request: MailgunRequest,
    config: EmailChannel,
    sender_email: str,
    sender_name: str,
) -> tuple[str, str]:
    """Recover the original sender when DMARC-compliant forwarding rewrote From.

    Google Groups / Workspace and other forwarders rewrite the From header to
    the group address when the original sender's domain has a strict DMARC
    policy (p=quarantine or p=reject).  The rewritten From looks like:

        "'Real Name' via GroupName" <group@example.com>

    The original sender is preserved in X-Original-From or Reply-To.

    We gate recovery on two signals to reduce spoofing risk:
      1. sender_email matches the channel's own from_email
      2. the display name contains " via " (the fingerprint left by forwarders)

    An attacker who forges From to config.from_email but omits the " via "
    pattern will not trigger recovery.

    Known limitation: if a team member sends from config.from_email with
    " via " in their display name, recovery would fire. In practice this
    is vanishingly unlikely — the "via" pattern is injected by mail
    forwarders, not by human MUAs.
    """
    if sender_email.lower() != config.from_email.lower():
        return sender_email, sender_name

    if " via " not in sender_name.lower():
        return sender_email, sender_name

    logger.info(
        "email_inbound_dmarc_rewrite_detected",
        team_id=config.team_id,
        from_header=request.POST.get("from", ""),
    )

    # 1. Try X-Original-From (set by Google Groups/Workspace)
    x_original = request.POST.get("X-Original-From", "") or request.POST.get("X-Original-Sender", "")
    if x_original:
        orig_name, orig_email = parseaddr(x_original)
        if orig_email and _is_plausible_email(orig_email):
            return orig_email, orig_name or orig_email.split("@")[0]

    # 2. Try Reply-To (most forwarding services preserve this)
    reply_to = request.POST.get("Reply-To", "")
    if reply_to:
        rt_name, rt_email = parseaddr(reply_to)
        if rt_email and rt_email.lower() != config.from_email.lower() and _is_plausible_email(rt_email):
            return rt_email, rt_name or rt_email.split("@")[0]

    # 3. Neither header yielded a usable address. Strip " via <GroupName>"
    #    from the display name as a cosmetic fix.
    logger.warning(
        "email_inbound_dmarc_rewrite_unrecoverable",
        team_id=config.team_id,
        from_header=request.POST.get("from", ""),
    )
    sender_name = _VIA_SUFFIX_RE.sub("", sender_name).strip("'\"").strip()

    return sender_email, sender_name


def _dkim_aligned_with_sender(request: MailgunRequest, sender_domain: str) -> bool:
    if not _mailgun_authentication_passed(request, "X-Mailgun-Dkim-Check-Result"):
        return False

    signing_domains: list[str] = []
    for signature in _message_header_values(request, "DKIM-Signature"):
        tags = _dkim_signature_tags(signature)
        # An `l` tag limits the signature to a body prefix, so text after the prefix has no verified author.
        if "l" in tags:
            return False
        signing_domains.append(tags.get("d", "").rstrip(".").lower())
    return bool(signing_domains) and all(domain == sender_domain for domain in signing_domains)


def _sender_authenticated(request: MailgunRequest, sender_email: str) -> bool:
    """Verify the From header domain before trusting it for identity.

    Mailgun SPF checks can fail for legitimate senders, so aligned DKIM is accepted as a fallback.
    A DKIM pass is trusted only when every signature uses the From domain, which prevents an unrelated
    valid signature from authenticating a forged From address.
    """
    envelope_sender = request.POST.get("sender", "")
    envelope_domain = envelope_sender.rsplit("@", 1)[-1].lower() if "@" in envelope_sender else ""
    from_domain = sender_email.rsplit("@", 1)[-1].lower() if "@" in sender_email else ""
    if not envelope_domain or not from_domain or envelope_domain != from_domain:
        return False

    spf_passed = _mailgun_authentication_passed(request, "X-Mailgun-Spf")
    return spf_passed or _dkim_aligned_with_sender(request, from_domain)


def _outbound_sender_authenticated(request: MailgunRequest, sender_email: str) -> bool:
    _, envelope_sender = parseaddr(request.POST.get("sender", ""))
    return envelope_sender.strip().lower() == sender_email.lower() and _sender_authenticated(request, sender_email)


def _is_valid_from_email(email: str) -> bool:
    if len(email) > MAX_EMAIL_ADDRESS_LENGTH:
        return False
    try:
        validate_email(email)
    except ValidationError:
        return False
    return True


def _unfold_from_header(value: str) -> str | None:
    unfolded = _FOLDED_FROM_BREAK_RE.sub("", value)
    if "\r" in unfolded or "\n" in unfolded:
        return None
    return unfolded


def _has_rejected_control_characters(value: str) -> bool:
    return any(char != "\t" and unicodedata.category(char) == "Cc" for char in value)


def _parse_rfc_from_header(value: str) -> tuple[str, str] | None:
    # The header parser accepts a trailing empty list member without recording a defect.
    if value.strip().endswith(","):
        return None
    try:
        message = EmailMessage(policy=policy.default)
        message["From"] = value
        header = message["From"]

        if header.defects or len(header.addresses) != 1:
            return None
        if any(group.display_name is not None for group in header.groups):
            return None

        address = header.addresses[0]
        email = address.addr_spec
        if not _is_valid_from_email(email):
            return None

        name, parsed_email = parseaddr(value)
    except (TypeError, ValueError, RecursionError):
        return None

    if parsed_email == email:
        return name, email
    return address.display_name, email


def _valid_decoded_comma_display_name(display_name: str) -> bool:
    if not display_name.strip() or "," not in display_name:
        return False
    if any(char in _DECODED_DISPLAY_FORBIDDEN_CHARS for char in display_name):
        return False
    return all(part.strip() for part in display_name.split(","))


def _parse_decoded_comma_display_name_from_header(value: str) -> tuple[str, str] | None:
    if "=?" in value or "?=" in value:
        return None
    match = _SINGLE_ANGLE_ADDRESS_RE.fullmatch(value.strip())
    if match is None or not _valid_decoded_comma_display_name(match.group("name")):
        return None
    recovered_email = match.group("email")
    if not _is_valid_from_email(recovered_email):
        return None
    return match.group("name").strip(), recovered_email


def _parse_from_header(value: str) -> tuple[str, str]:
    """Parse exactly one validated sender from a webhook From field.

    parseaddr accepts trailing empty list members as if the header named one sender, so it cannot
    be trusted until the header has been validated as one complete mailbox. The strict parser handles
    valid RFC forms. The compatibility pass is only for the decoded unquoted Last-comma-First shape
    Mailgun produces after RFC 2047 decoding: it must contain a literal comma and no encoded-word
    markers. Strict-parser defects in every other shape are final.

    CRLF followed by space or tab is a header fold and is unfolded before parsing. Any other CR or LF
    cannot be a continuation inside this convenience field and names no sender. After valid folds are
    removed, HTAB is the only control character allowed. NUL and the remaining control characters name
    no sender because persisting them can make the database write fail.
    """
    if len(value) > MAX_WEBHOOK_FROM_LENGTH:
        return "", ""
    unfolded_value = _unfold_from_header(value)
    if unfolded_value is None or _has_rejected_control_characters(unfolded_value):
        return "", ""
    try:
        return (
            _parse_rfc_from_header(unfolded_value)
            or _parse_decoded_comma_display_name_from_header(unfolded_value)
            or ("", "")
        )
    except RecursionError:
        return "", ""


def _outbound_sender_email(request: MailgunRequest) -> str:
    from_header = request.POST.get("from", "")
    _, sender_email = _parse_from_header(from_header)
    if not sender_email and not from_header.strip():
        sender_email = request.POST.get("sender", "")
    return sender_email.strip().lower()[:400]


def _parse_message_ids(value: str) -> tuple[str, ...]:
    message_ids = _MESSAGE_ID_RE.findall(value)
    if not message_ids:
        message_ids = value.split()
    return tuple(dict.fromkeys(message_id.strip()[:998] for message_id in message_ids if message_id.strip()))


def _iter_message_header_values(request: MailgunRequest, header_name: str) -> Iterator[str]:
    direct_value = request.POST.get(header_name, "")
    if direct_value:
        yield direct_value

    raw_headers = request.POST.get("message-headers", "")
    if not raw_headers:
        return
    try:
        parsed_headers = json.loads(raw_headers)
    except (TypeError, ValueError):
        return
    if not isinstance(parsed_headers, list):
        return
    for header in parsed_headers:
        if (
            isinstance(header, list)
            and len(header) == 2
            and isinstance(header[0], str)
            and isinstance(header[1], str)
            and header[0].lower() == header_name.lower()
        ):
            yield header[1]


def _message_header_values(request: MailgunRequest, header_name: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_iter_message_header_values(request, header_name)))


def _trusted_relay_requester(
    request: MailgunRequest,
    config: EmailChannel,
    sender_email: str,
) -> EmailAddress | None:
    trusted_sender = config.trusted_relay_sender.strip().lower()
    if config.kind != EmailChannelKind.SUPPORT or not trusted_sender or sender_email.lower() != trusted_sender:
        return None

    _, envelope_sender = parseaddr(request.POST.get("sender", ""))
    if envelope_sender.strip().lower() != trusted_sender or not _sender_authenticated(request, sender_email):
        logger.warning(
            "email_inbound_trusted_relay_rejected",
            team_id=config.team_id,
            config_id=str(config.id),
            reason="sender_not_authenticated",
        )
        return None

    excluded_addresses = {
        trusted_sender,
        config.from_email.lower(),
    }
    _, inbound_recipient = parseaddr(request.POST.get("recipient", ""))
    inbound_domain = inbound_recipient.rpartition("@")[2].lower()
    # Without SPF, a replay of relay-signed mail can add a requester header that DKIM does not cover.
    # So DKIM-only mail can name a requester only in a single header that every signature covers.
    spf_passed = _mailgun_authentication_passed(request, "X-Mailgun-Spf")
    dkim_signed_headers = frozenset() if spf_passed else _headers_signed_by_every_dkim_signature(request)
    for header_name in ("X-PostHog-Requester", "Reply-To"):
        header_values = _message_header_values(request, header_name)
        if not spf_passed and (header_name.lower() not in dkim_signed_headers or len(header_values) != 1):
            continue
        for header_value in header_values:
            for requester_name, requester_email in getaddresses([header_value]):
                normalized_email = requester_email.strip().lower()
                if (
                    not _is_plausible_email(normalized_email)
                    or normalized_email in excluded_addresses
                    or _extract_inbound_token(normalized_email) is not None
                    or (inbound_domain and normalized_email.rpartition("@")[2] == inbound_domain)
                ):
                    continue
                return EmailAddress(
                    name=requester_name.strip()[:400] or normalized_email.split("@")[0],
                    email=normalized_email,
                )

    logger.warning(
        "email_inbound_trusted_relay_rejected",
        team_id=config.team_id,
        config_id=str(config.id),
        reason="requester_missing",
    )
    return None


def _forwarding_challenge_tokens(request: MailgunRequest) -> tuple[str, ...]:
    tokens: list[str] = []
    seen: set[str] = set()

    def append_token(raw_token: str) -> bool:
        token = raw_token.strip()
        if not token or len(token) > 1000 or token in seen:
            return False
        seen.add(token)
        tokens.append(token)
        return len(tokens) >= MAX_FORWARDING_CHALLENGE_TOKENS

    for header_value in _iter_message_header_values(request, FORWARDING_CHALLENGE_HEADER):
        if append_token(header_value):
            return tuple(tokens)
    for field_name in ("body-html", "body-plain", "stripped-text"):
        for match in _FORWARDING_CHALLENGE_RE.finditer(request.POST.get(field_name, "")):
            if append_token(match.group("token")):
                return tuple(tokens)
    return tuple(tokens)


def _mailgun_authentication_passed(request: MailgunRequest, header_name: str) -> bool:
    results = tuple(
        dict.fromkeys(value.strip().lower() for value in _message_header_values(request, header_name) if value.strip())
    )
    return results == ("pass",)


def _dkim_signature_tags(signature: str) -> dict[str, str]:
    """Parse a DKIM tag list, and return no tags when verifiers can read the list in more than one way.

    RFC 6376 section 3.2 makes tag names case-sensitive and forbids a repeated name, and it defines only
    lowercase names. A verifier that folds case reads `D` as the `d` tag, and a verifier that follows the RFC
    ignores it. A repeated name leaves open which value the verifier used. An extension name with an
    uppercase letter stays valid when no other name matches it after case folding.

    A signature is ASCII on the wire, and each part between semicolons is a `name=value` tag. Other
    characters, or a part that is not a tag, mean that something decoded the header after the verifier read
    it, so the tag list here is not the list the verifier checked. These two checks do not catch every
    decoded header.
    """
    if not _DKIM_SIGNATURE_TEXT_RE.fullmatch(signature):
        return {}
    tags: dict[str, str] = {}
    folded_names: set[str] = set()
    for raw_tag in signature.split(";"):
        key, separator, value = raw_tag.partition("=")
        if not separator:
            if raw_tag.strip():
                return {}
            continue
        name = key.strip()
        folded_name = name.lower()
        if folded_name in folded_names or (name != folded_name and folded_name in _DKIM_TAG_NAMES):
            return {}
        folded_names.add(folded_name)
        tags[name] = value.strip()
    return tags


def _dkim_signed_headers(tags: dict[str, str]) -> frozenset[str]:
    return frozenset(header.strip().lower() for header in tags.get("h", "").split(":"))


def _headers_signed_by_every_dkim_signature(request: MailgunRequest) -> frozenset[str]:
    signed_headers: frozenset[str] | None = None
    for signature in _message_header_values(request, "DKIM-Signature"):
        headers = _dkim_signed_headers(_dkim_signature_tags(signature))
        signed_headers = headers if signed_headers is None else signed_headers & headers
    return signed_headers or frozenset()


def _dkim_signing_domains(request: MailgunRequest) -> tuple[str, ...]:
    domains: list[str] = []
    for signature in _message_header_values(request, "DKIM-Signature"):
        tags = _dkim_signature_tags(signature)
        signed_headers = _dkim_signed_headers(tags)
        domain = tags.get("d", "").rstrip(".").lower()
        if not domain or not {"from", "subject"}.issubset(signed_headers) or "l" in tags:
            return ()
        domains.append(domain)
    return tuple(dict.fromkeys(domains))


def _is_auto_generated(request: MailgunRequest) -> bool:
    """Report whether the message announces itself as machine-generated."""
    for value in _message_header_values(request, "Auto-Submitted"):
        # The header carries optional parameters, e.g. "auto-replied; owner-token=...".
        if value.partition(";")[0].strip().lower() not in ("", AUTO_SUBMITTED_HUMAN_VALUE):
            return True

    for value in _message_header_values(request, "Precedence"):
        if value.strip().lower() in AUTORESPONDER_PRECEDENCE_VALUES:
            return True

    return any(_message_header_values(request, header_name) for header_name in AUTORESPONDER_HEADERS)


def _parse_addresses(value: str) -> tuple[EmailAddress, ...]:
    addresses: list[EmailAddress] = []
    seen: set[str] = set()
    for name, address in getaddresses([value]):
        normalized_email = address.strip().lower()[:400]
        if not normalized_email or normalized_email in seen:
            continue
        seen.add(normalized_email)
        addresses.append(EmailAddress(name=name.strip()[:400], email=normalized_email))
        if len(addresses) >= MAX_RECIPIENTS:
            break
    return tuple(addresses)


def _parse_sent_at(request: MailgunRequest) -> datetime:
    now = timezone.now()
    date_header = request.POST.get("Date", "") or request.POST.get("date", "")
    if date_header:
        try:
            sent_at = parsedate_to_datetime(date_header)
            if sent_at.tzinfo is None:
                sent_at = sent_at.replace(tzinfo=UTC)
            if sent_at <= now + MAX_SENT_AT_CLOCK_SKEW:
                return sent_at
            logger.warning("email_inbound_future_date_header")
        except (TypeError, ValueError, OverflowError):
            logger.warning("email_inbound_invalid_date_header")

    webhook_timestamp = request.POST.get("timestamp", "")
    if webhook_timestamp:
        try:
            return datetime.fromtimestamp(float(webhook_timestamp), tz=UTC)
        except (ValueError, OverflowError):
            logger.warning("email_inbound_invalid_timestamp")
    return now


def _parse_inbound_email(request: MailgunRequest, config: EmailChannel) -> ParsedEmail | None:
    message_ids = _parse_message_ids(request.POST.get("Message-Id", ""))
    if not message_ids:
        return None

    sender_name, parsed_sender_email = _parse_from_header(request.POST.get("from", ""))
    sender_email = parsed_sender_email
    if not sender_email:
        sender_email = request.POST.get("sender", "")
    sender_email = sender_email.strip().lower()[:400]
    if not sender_name:
        sender_name = sender_email.split("@")[0] if sender_email else "Unknown"
    relay_sender: EmailAddress | None = None
    sender_authenticated = _sender_authenticated(request, sender_email)
    relay_requester = _trusted_relay_requester(request, config, sender_email) if parsed_sender_email else None
    if relay_requester is not None:
        relay_sender = EmailAddress(name=sender_name[:400], email=sender_email)
        sender_email = relay_requester.email
        sender_name = relay_requester.name
        sender_authenticated = False
    else:
        recovered_email, recovered_name = _recover_dmarc_rewritten_sender(
            request,
            config,
            sender_email,
            sender_name,
        )
        if recovered_email.lower() != sender_email.lower():
            sender_authenticated = False
        sender_email = recovered_email
        sender_name = recovered_name

    stripped_text = request.POST.get("stripped-text", "")
    stripped_signature = request.POST.get("stripped-signature", "")
    if stripped_signature and stripped_text:
        stripped_text = f"{stripped_text}\n\n{stripped_signature}"

    in_reply_to_ids = _parse_message_ids(request.POST.get("In-Reply-To", ""))
    attachments: list[UploadedFile] = []
    for key in list(request.FILES.keys())[:MAX_ATTACHMENTS]:
        uploaded_file = cast(UploadedFile, request.FILES[key])
        if uploaded_file.size is not None and uploaded_file.size > MAX_ATTACHMENT_SIZE:
            logger.warning(
                "email_inbound_attachment_too_large",
                team_id=config.team_id,
                file_name=uploaded_file.name,
                size=uploaded_file.size,
            )
            continue
        attachments.append(uploaded_file)

    return ParsedEmail(
        message_id=message_ids[0],
        in_reply_to=in_reply_to_ids[0] if in_reply_to_ids else None,
        references=_parse_message_ids(request.POST.get("References", "")),
        sent_at=_parse_sent_at(request),
        sender=EmailAddress(name=sender_name[:400], email=sender_email),
        to_recipients=_parse_addresses(request.POST.get("To", "")),
        cc_recipients=_parse_addresses(request.POST.get("Cc", "")),
        subject=request.POST.get("subject", "")[:500],
        body_plain=request.POST.get("body-plain", "")[:MAX_EMAIL_BODY_LENGTH],
        stripped_text=stripped_text[:MAX_EMAIL_BODY_LENGTH],
        body_html=request.POST.get("body-html", "")[:MAX_EMAIL_BODY_LENGTH],
        stripped_html=request.POST.get("stripped-html", "")[:MAX_EMAIL_BODY_LENGTH],
        sender_authenticated=sender_authenticated,
        dkim_passed=_mailgun_authentication_passed(request, "X-Mailgun-Dkim-Check-Result"),
        dkim_signing_domains=_dkim_signing_domains(request),
        capture_address=request.POST.get("recipient", "").strip().lower(),
        attachments=tuple(attachments),
        forwarding_challenge_tokens=_forwarding_challenge_tokens(request),
        auto_generated=_is_auto_generated(request),
        relay_sender=relay_sender,
    )


def _is_self_addressed(*, config: EmailChannel, inbound_token: str, sender_email: str) -> bool:
    """Report whether the inbox received a message that claims to come from itself."""
    sender = sender_email.strip().lower()
    return bool(sender) and (sender == config.from_email.lower() or sender.startswith(f"team-{inbound_token}@"))


def _collect_participants(
    to_recipients: tuple[EmailAddress, ...],
    cc_recipients: tuple[EmailAddress, ...],
    inbound_token: str,
    channel_email: str,
    sender_email: str,
) -> list[str]:
    """Collect the other people on the thread from the To + Cc headers.

    Excludes the support inbox itself (the Mailgun team-<token>@ inbound address
    and the channel's own from_email) and the sender, since none of those are
    "other participants" — they're the mailbox we received on, or the person we
    reply back to. The result is what we keep CC'd on outbound replies, so a
    direct recipient (someone in To with the support address only CC'd) stays on
    the thread instead of being dropped.
    """
    team_inbound_address = f"team-{inbound_token}@"
    excluded = {channel_email.lower(), sender_email.lower()}
    participants: list[str] = []
    for recipient in (*to_recipients, *cc_recipients):
        low = recipient.email.lower()
        if not low or low in excluded or low.startswith(team_inbound_address):
            continue
        if low not in participants:
            participants.append(low)
    return participants


def _resolve_team_member(email: str, team: Team) -> User | None:
    """Match a sender email to a PostHog user within the team's organization."""
    if not email:
        return None
    membership = (
        OrganizationMembership.objects.filter(
            organization_id=team.organization_id,
            user__email__iexact=email,
        )
        .select_related("user")
        .first()
    )
    return membership.user if membership else None


def _team_member_emails(team: Team, emails: Iterable[str]) -> set[str]:
    return set(
        OrganizationMembership.objects.filter(organization_id=team.organization_id)
        .annotate(member_email=Lower("user__email"))
        .filter(member_email__in=[email.lower() for email in emails])
        .values_list("member_email", flat=True)
    )


@frozen
class _ForwardedMessage:
    sender: EmailAddress
    subject: str


def _has_open_angle_bracket(value: str) -> bool:
    return "<" in value and ">" not in value.rpartition("<")[2]


def _is_reply_header(line: str) -> bool:
    # Reply headers name the sender's address and end in a colon in every language, as in `schrieb a@example.com:`.
    return "@" in line and line.endswith((":", "："))


def _first_forwarded_email(content: str) -> str:
    """The first forwarded email in a forward, without the note above it or any later forward below it."""
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    first = _FORWARD_MARKER_RE.search(text)
    if first is None:
        return ""
    following = _FORWARD_MARKER_RE.search(text, first.end())
    block = text[first.start() : following.start() if following else len(text)]
    return block.strip()[:MAX_FORWARDED_EMAIL_CONTEXT_LENGTH]


def _forwarded_message(body_plain: str) -> _ForwardedMessage | None:
    """Read the headers of the message a team member forwarded below their own note."""
    text = body_plain.replace("\r\n", "\n").replace("\r", "\n")
    marker = _FORWARD_MARKER_RE.search(text)
    if marker is None:
        return None
    above = (line.strip() for line in text[: marker.start()].split("\n"))
    if any(
        _QUOTED_MAIL_LINE_RE.search(line) or _FORWARDED_HEADER_RE.match(line) or _is_reply_header(line)
        for line in above
    ):
        return None
    headers: dict[str, str] = {}
    key = ""
    for raw_line in text[marker.end() :].split("\n", MAX_FORWARDED_HEADER_LINES)[1:MAX_FORWARDED_HEADER_LINES]:
        line = raw_line.removeprefix(">").strip()
        header = _FORWARDED_HEADER_RE.match(line)
        if not line:
            # Superhuman puts a blank line between headers, so a blank line only ends the current header.
            key = ""
        elif header is not None:
            key = header.group("key").lower()
            headers.setdefault(key, header.group("value").strip())
        elif key and (key != "from" or _has_open_angle_bracket(headers[key])):
            # Mail clients wrap long headers, so `Name <` and `address>` can sit on separate lines.
            headers[key] = f"{headers[key]} {line}"
        elif headers:
            break
        else:
            return None
    from_value = headers.get("from", "")
    if len(from_value) > MAX_FORWARDED_FROM_LENGTH:
        return None
    name, address = parseaddr(from_value)
    address = address.strip().lower()
    if not _is_plausible_email(address) or _VIA_SUFFIX_RE.search(name):
        return None
    return _ForwardedMessage(
        sender=EmailAddress(name=name.strip("*'\" ")[:400] or address.split("@")[0], email=address),
        subject=headers.get("subject", "")[:500],
    )


def _forward_attribution_enabled(team: Team) -> bool:
    # Targeted by project group like the other support flags. The backend SDK only sends the group
    # properties listed here, and a flag-service failure keeps the forward on the team member.
    try:
        return bool(
            posthoganalytics.feature_enabled(
                FORWARD_ATTRIBUTION_FLAG,
                str(team.uuid),
                groups={"organization": str(team.organization_id), "project": str(team.id)},
                group_properties={
                    "organization": {"id": str(team.organization_id)},
                    "project": {"id": str(team.id), "uuid": str(team.uuid)},
                },
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception as e:
        logger.warning("email_inbound_forward_flag_eval_failed", team_id=team.id, error=str(e))
        return False


def _forwarded_original_message(email: ParsedEmail, config: EmailChannel) -> _ForwardedMessage | None:
    """Find the message a team member forwarded, when the forward went only to the team."""
    forwarded = _forwarded_message(email.body_plain)
    if forwarded is None or not _forward_attribution_enabled(config.team):
        return None
    sender = forwarded.sender
    recipients = {recipient.email for recipient in (*email.to_recipients, *email.cc_recipients)}
    sender_domain = email.sender.email.rpartition("@")[2]
    forwarder_domain = None if sender_domain in _MAILBOX_PROVIDER_DOMAINS else sender_domain
    internal_addresses = {
        address.lower()
        for address in EmailChannel.objects.filter(team_id=config.team_id).values_list("from_email", flat=True)
    }
    internal_addresses.add(config.trusted_relay_sender.strip().lower())
    internal_addresses |= _team_member_emails(config.team, {sender.email, *recipients})

    def is_internal(address: str) -> bool:
        return (
            address in internal_addresses
            or address.rpartition("@")[2] == forwarder_domain
            or _extract_inbound_token(address) == config.inbound_token
        )

    if is_internal(sender.email) or any(not is_internal(address) for address in recipients - {sender.email}):
        return None
    return forwarded


def _process_support_email(
    *,
    config: EmailChannel,
    inbound_token: str,
    email: ParsedEmail,
) -> None:
    team = config.team
    settings_dict = team.conversations_settings or {}
    if not settings_dict.get("email_enabled"):
        logger.info("email_inbound_disabled", team_id=team.id)
        return

    if EmailMessageMapping.objects.filter(message_id=email.message_id, team=team).exists():
        logger.info("email_inbound_duplicate", message_id=email.message_id)
        return

    existing_ticket = _find_thread_ticket(team.id, email.in_reply_to, email.references)
    if existing_ticket is not None and existing_ticket.deleted_at is not None:
        # Threading headers point at a deleted ticket. A new ticket would split the thread.
        logger.info(
            "email_inbound_deleted_ticket",
            team_id=team.id,
            ticket_id=str(existing_ticket.id),
            message_id=email.message_id,
        )
        return

    posthog_user = _resolve_team_member(email.sender.email, team) if email.sender_authenticated else None
    is_team_member = posthog_user is not None
    forwarded = _forwarded_original_message(email, config) if is_team_member and existing_ticket is None else None
    if forwarded is not None:
        logger.info("email_inbound_forward_attributed", team_id=team.id, message_id=email.message_id)

    sender_name = email.sender.name
    sender_email = email.sender.email
    cc_list = _collect_participants(
        to_recipients=email.to_recipients,
        cc_recipients=email.cc_recipients,
        inbound_token=inbound_token,
        channel_email=config.from_email,
        sender_email=sender_email,
    )

    body = email.body_with_matching_html(prefer_stripped=bool(existing_ticket))
    normalized_body_plain = email.body_plain.replace("\r\n", "\n").replace("\r", "\n").strip()
    normalized_display_body = body.text.replace("\r\n", "\n").replace("\r", "\n").strip()
    full_body_plain = (
        recover_links_from_html(email.body_plain, email.body_html)
        if normalized_body_plain and normalized_body_plain != normalized_display_body
        else None
    )
    content = recover_links_from_html(body.text, body.html)
    forwarded_email = _first_forwarded_email(content) if forwarded else ""

    try:
        with transaction.atomic():
            ticket: Ticket | None = None
            if existing_ticket:
                ticket = Ticket.objects.select_for_update().filter(id=existing_ticket.id, team=team).first()
                if not ticket:
                    # Deleted between the lookup and the lock. Do not open a second ticket.
                    if Ticket.all_objects.filter(id=existing_ticket.id, team=team, deleted_at__isnull=False).exists():
                        logger.info(
                            "email_inbound_deleted_ticket",
                            team_id=team.id,
                            ticket_id=str(existing_ticket.id),
                            message_id=email.message_id,
                        )
                        return
                    existing_ticket = None

            # After the deleted-ticket check, so a dropped email leaves no stored files behind.
            attachments = _extract_attachments(email.attachments, team)
            content, rich_content = _build_content_with_attachments(content, attachments)

            if not ticket:
                # A forward's From is unauthenticated body text, and its own To and Cc are the team's.
                requester = forwarded.sender if forwarded else email.sender
                subject = (
                    (forwarded.subject or _FORWARD_SUBJECT_PREFIX_RE.sub("", email.subject))
                    if forwarded
                    else email.subject
                )
                ticket = Ticket.objects.create_with_number(
                    team=team,
                    channel_source=Channel.EMAIL,
                    email_config=config,
                    widget_session_id="",
                    distinct_id=requester.email,
                    status=Status.NEW,
                    anonymous_traits={
                        **requester.as_dict(),
                        **({"email_relayed": True} if email.relay_sender is not None else {}),
                        **({"email_relayed": True, "email_forwarded": True} if forwarded else {}),
                    },
                    email_subject=subject,
                    email_from=requester.email,
                    cc_participants=[] if forwarded else cc_list,
                    unread_team_count=0 if is_team_member and not forwarded else 1,
                    identity_verified=email.sender_authenticated and not forwarded,
                )
            elif (
                email.sender_authenticated
                and not ticket.identity_verified
                and sender_email.lower() == (ticket.email_from or ticket.distinct_id or "").lower()
            ):
                # A later authenticated message promotes the thread to verified — but only when the
                # authenticated sender matches the identity already on the ticket. Otherwise a different
                # SPF-aligned sender could thread onto a ticket claiming someone else's identity and
                # falsely mark it verified.
                ticket.identity_verified = True
                ticket.save(update_fields=["identity_verified", "updated_at"])

            assert ticket is not None

            # Outsider To and Cc headers prove nothing, so only the requester's mail and team mail to them are public.
            requester_email = (ticket.email_from or "").lower()
            recipients = {recipient.email for recipient in (*email.to_recipients, *email.cc_recipients)}
            private_note = forwarded is not None or (
                (ticket.anonymous_traits or {}).get("email_forwarded") is True
                and sender_email != requester_email
                and not (is_team_member and requester_email in recipients)
            )

            item_context = {
                "author_type": "support" if is_team_member else "customer",
                "is_private": private_note,
                "from_email": True,
                "email_from": sender_email,
                "email_sender_authenticated": email.sender_authenticated,
                "email_from_name": sender_name,
                "email_relay_from": email.relay_sender.email if email.relay_sender is not None else None,
                "email_message_id": email.message_id,
                "email_attachments": attachments if attachments else None,
                "has_full_email_content": full_body_plain is not None,
                **({"email_forwarded": True, "forwarded_email": forwarded_email} if forwarded else {}),
            }

            comment = Comment.objects.create(
                team=team,
                scope="conversations_ticket",
                item_id=str(ticket.id),
                content=content,
                rich_content=rich_content,
                item_context=item_context,
                created_by=posthog_user,
            )

            if existing_ticket:
                # The requester is already the reply target (to=email_from); when another
                # participant reply-alls, the requester shows up in their To/Cc and must not
                # be folded into cc_participants or replies would deliver to them twice.
                ticket_from = (ticket.email_from or "").lower()
                cc_list = [] if private_note else [addr for addr in cc_list if addr != ticket_from]
                qs = Ticket.objects.filter(id=ticket.id, team=team)
                if not is_team_member and cc_list:
                    qs.update(
                        unread_team_count=F("unread_team_count") + 1,
                        cc_participants=list(dict.fromkeys(ticket.cc_participants + cc_list)),
                    )
                elif not is_team_member:
                    qs.update(unread_team_count=F("unread_team_count") + 1)
                elif cc_list:
                    qs.update(cc_participants=list(dict.fromkeys(ticket.cc_participants + cc_list)))

            EmailMessageMapping.objects.create(
                message_id=email.message_id,
                team=team,
                ticket=ticket,
                comment=comment,
                full_body_plain=full_body_plain,
            )
    except IntegrityError:
        logger.info("email_inbound_duplicate_race", message_id=email.message_id)
        return

    logger.info(
        "email_inbound_processed",
        team_id=team.id,
        ticket_id=str(ticket.id),
        is_reply=existing_ticket is not None,
    )


def _is_outbound_capture_recipient(recipient: str) -> bool:
    local_part, separator, domain = recipient.strip().lower().rpartition("@")
    return local_part == OUTBOUND_CAPTURE_LOCAL_PART and bool(separator and domain)


def _has_external_recipient(*, config: EmailChannel, email: ParsedEmail) -> bool:
    recipient_emails = {
        recipient.email
        for recipient in (*email.to_recipients, *email.cc_recipients)
        if recipient.email and recipient.email != email.capture_address
    }
    if not recipient_emails:
        return False

    internal_emails = {
        member_email.lower()
        for member_email in OrganizationMembership.objects.filter(
            organization_id=config.team.organization_id,
            user__email__in=recipient_emails,
            user__is_active=True,
        ).values_list("user__email", flat=True)
    }
    internal_emails.add(config.from_email.lower())
    if config.owner is not None:
        internal_emails.add(config.owner.email.lower())
    return bool(recipient_emails - internal_emails)


def _channel_for_inbound_token(inbound_token: str) -> EmailChannel | None:
    """The channel the inbound address belongs to, or None when no channel here holds it.

    A cancelled statement raises, because a lookup that never finished is not an answer. Callers
    let it out rather than guessing past it.
    """
    with bounded_statement_timeout(_CHANNEL_LOOKUP_TIMEOUT_MS, models=[EmailChannel]):
        return EmailChannel.objects.select_related("team", "owner").filter(inbound_token=inbound_token).first()


def _channel_for_outbound_sender(sender_email: str) -> EmailChannel | None:
    """The active customer-communication channel that sends as this address, or None.

    Only an active channel counts. A channel still waiting for its forwarding confirmation is not
    sending mail yet, so a capture claiming to come from it belongs to whichever region does hold
    an active one.
    """
    with bounded_statement_timeout(_CHANNEL_LOOKUP_TIMEOUT_MS, models=[EmailChannel]):
        return (
            EmailChannel.objects.select_related("team", "owner")
            .filter(
                kind=EmailChannelKind.CUSTOMER_COMMUNICATION,
                connection_status=EmailChannelConnectionStatus.ACTIVE,
                from_email__iexact=sender_email,
            )
            .first()
        )


def mailgun_sender_is_active_here(sender_email: str) -> bool:
    """Whether this region holds an active customer-communication channel for this sender.

    The other region asks this before it ingests a captured outbound message. It is a lookup and
    nothing else: the asking region decides what to do with the answer.
    """
    return bool(sender_email) and _channel_for_outbound_sender(sender_email) is not None


def _other_region_sender_status_url() -> str | None:
    """The other region's sender-status URL, or None when this deployment is the other region.

    `posthog.regions.is_primary_region` answers the same question from a request host, and nothing
    here sees a request any more. `SITE_URL` is this deployment's own address, which is how
    `posthog.regions` derives the primary domain in development, so comparing the two says which
    region this is without a second source for it. Only the primary asks, because the secondary
    would otherwise ask itself and find its own channel.
    """
    if settings.DEBUG:
        # A development server is both region domains at once, so it would probe itself over a
        # scheme it does not serve and fail every local outbound capture. There is no second
        # region to be ambiguous with there.
        return None
    if urlparse(settings.SITE_URL).netloc != PRIMARY_REGION_DOMAIN:
        return None
    return f"https://{SECONDARY_REGION_DOMAIN}{SENDER_STATUS_PATH}"


def _answered_that_the_sender_is_absent(response: requests.Response) -> bool:
    """Whether a 404 came from the sender-status route, and not from a region that lacks it.

    A region running the previous version has no such route, so Django answers its own 404 page.
    The status alone cannot tell the two apart, and an unanswered question has to read as unknown
    rather than as absent.
    """
    try:
        return response.json() == SENDER_STATUS_ABSENT_BODY
    except ValueError:
        return False


def _sender_is_active_in_other_region(request: MailgunRequest, sender_email: str) -> bool:
    """Ask the other region whether it also holds an active channel for this sender.

    Channel uniqueness is per region, so a sender active in both would otherwise attach one team's
    private outbound mail to the other team's thread. The probe replays the delivery's own Mailgun
    signature triple, which is the proof the endpoint checks, exactly as the old `sender_lookup`
    mode on the webhook path did.
    """
    target_url = _other_region_sender_status_url()
    if target_url is None:
        return False

    try:
        response = requests.post(
            target_url,
            data={
                "timestamp": request.POST.get("timestamp", ""),
                "token": request.POST.get("token", ""),
                "signature": request.POST.get("signature", ""),
                "sender": sender_email,
            },
            timeout=_SENDER_STATUS_TIMEOUT_SECONDS,
        )
    except RequestException as error:
        raise MailgunSenderProbeError(f"sender status request failed: {error}") from error

    if response.status_code == SENDER_STATUS_ACTIVE:
        return True
    if response.status_code == SENDER_STATUS_ABSENT and _answered_that_the_sender_is_absent(response):
        return False
    raise MailgunSenderProbeError(f"sender status answered {response.status_code}")


def _ownership_of_channel(channel: EmailChannel | None) -> DeliveryOwnership:
    """A channel this region does not hold is `ELSEWHERE` rather than undecided.

    The other region is the only one that can tell a channel it holds from one nobody holds, so
    the delivery has to reach it. This takes an answered lookup: a lookup that never finished has
    not shown that no channel here holds the delivery either.
    """
    return DeliveryOwnership.LOCAL if channel is not None else DeliveryOwnership.ELSEWHERE


def mailgun_inbound_delivery_ownership(delivery: WebhookDelivery) -> DeliveryOwnership:
    """Which region holds the channel this inbound address belongs to.

    A lookup that raised, the statement timeout included, propagates rather than answering
    `ELSEWHERE`. Ingress turns that into Mailgun's retry status, so the message is asked for again
    instead of being forwarded to a region that may not hold the channel either.
    """
    request = MailgunRequest(delivery)
    inbound_token = _extract_inbound_token(request.POST.get("recipient", ""))
    if not inbound_token:
        # Nothing in the delivery names a channel, so no region can claim it.
        return DeliveryOwnership.UNDECIDED

    return _ownership_of_channel(_channel_for_inbound_token(inbound_token))


def mailgun_outbound_delivery_ownership(delivery: WebhookDelivery) -> DeliveryOwnership:
    """Which region holds the channel this captured message was sent from.

    An unauthenticated sender is undecided rather than elsewhere: the From header is the only
    thing naming a channel, and an unauthenticated one must not make this region replay the
    delivery to the other one.
    """
    request = MailgunRequest(delivery)
    if not _is_outbound_capture_recipient(request.POST.get("recipient", "")):
        return DeliveryOwnership.UNDECIDED

    sender_email = _outbound_sender_email(request)
    if not sender_email or not _outbound_sender_authenticated(request, sender_email):
        return DeliveryOwnership.UNDECIDED

    # A raised lookup costs the receipt here for one more reason than on the inbound route: the
    # same sender can be active in both regions, so forwarding on an unfinished lookup hands the
    # capture to a region that ingests it at once, because only the primary runs the ambiguity
    # probe.
    return _ownership_of_channel(_channel_for_outbound_sender(sender_email))


def mailgun_capture_delivery_ownership(delivery: WebhookDelivery) -> DeliveryOwnership:
    """The catch-all route serves both directions, so the recipient picks the ownership question."""
    if _is_outbound_capture_recipient(MailgunRequest(delivery).POST.get("recipient", "")):
        return mailgun_outbound_delivery_ownership(delivery)
    return mailgun_inbound_delivery_ownership(delivery)


def mailgun_legacy_sender_lookup_status(delivery: WebhookDelivery) -> int:
    """The status the outbound route answered a `sender_lookup=1` probe with, before ingress.

    The ownership answer is the same question in the shape ingress asks it, so it decides this one
    too and the two cannot drift. Only the recipient differs: the old route answered 400 for a
    recipient that is not the capture address, where ownership calls that undecided. Delete this
    together with the provider that reaches it, once both regions run the ingress version.
    """
    if not _is_outbound_capture_recipient(MailgunRequest(delivery).POST.get("recipient", "")):
        return 400
    ownership = mailgun_outbound_delivery_ownership(delivery)
    if ownership is DeliveryOwnership.UNDECIDED:
        return 200
    return SENDER_STATUS_ACTIVE if ownership is DeliveryOwnership.LOCAL else SENDER_STATUS_ABSENT


def accept_mailgun_outbound_message(delivery: WebhookDelivery) -> None:
    """Record mail a customer's own agent sent, captured by the outbound route."""
    request = MailgunRequest(delivery)
    recipient = request.POST.get("recipient", "")
    if not _is_outbound_capture_recipient(recipient):
        logger.warning("email_outbound_invalid_recipient", recipient=recipient)
        return

    sender_email = _outbound_sender_email(request)
    if not sender_email or not _outbound_sender_authenticated(request, sender_email):
        logger.warning("email_outbound_unauthenticated_sender", sender_email=sender_email)
        return

    # Unguarded on purpose: a lookup that raises costs the delivery its receipt, so the dispatcher
    # releases the dedup mark and Mailgun's redelivery reaches this consumer again.
    config = _channel_for_outbound_sender(sender_email)
    if config is None:
        # Quiet on purpose: ingress reports a delivery no region here owns, off the ownership
        # answer this module gave it before dispatch.
        return

    if _sender_is_active_in_other_region(request, sender_email):
        logger.error(
            "email_outbound_sender_region_ambiguous",
            sender_email=sender_email,
            team_id=config.team_id,
            config_id=str(config.id),
        )
        return

    email = _parse_inbound_email(request, config)
    if email is None:
        logger.warning("email_outbound_no_message_id", team_id=config.team_id)
        return

    if not _has_external_recipient(config=config, email=email):
        logger.info("email_outbound_internal_only", team_id=config.team_id, config_id=str(config.id))
        return

    result = ingest_customer_email(
        team_id=config.team_id,
        channel=config,
        email=email,
        direction=EmailThreadMessageDirection.OUTBOUND,
    )
    logger.info(
        "customer_email_outbound_processed",
        team_id=config.team_id,
        config_id=str(config.id),
        thread_id=str(result.thread_id),
        message_id=str(result.message_id),
        created=result.created,
    )


def accept_mailgun_inbound_message(delivery: WebhookDelivery) -> None:
    """Turn mail sent to a PostHog inbox address into a ticket or a customer email thread."""
    request = MailgunRequest(delivery)
    recipient = request.POST.get("recipient", "")
    inbound_token = _extract_inbound_token(recipient)
    if not inbound_token:
        logger.warning("email_inbound_no_token", recipient=recipient)
        return

    # Unguarded on purpose, for the same reason as the outbound lookup above.
    config = _channel_for_inbound_token(inbound_token)
    if config is None:
        # Quiet on purpose: ingress reports a delivery no region here owns.
        return

    email = _parse_inbound_email(request, config)
    if email is None:
        logger.warning("email_inbound_no_message_id", team_id=config.team_id)
        return

    if email.auto_generated and _is_self_addressed(
        config=config, inbound_token=inbound_token, sender_email=email.sender.email
    ):
        # An autoresponder on the inbox address answers the inbox itself, and the answer arrives
        # back here as fresh mail. Accepting it starts a loop that runs until someone notices, so
        # drop it. Both conditions are required: a person whose mail was relayed with a rewritten
        # From still reaches us, and an external autoresponder still opens a ticket.
        logger.warning(
            "email_inbound_self_addressed_autoreply_dropped",
            team_id=config.team_id,
            config_id=str(config.id),
            message_id=email.message_id,
        )
        return

    if config.kind == EmailChannelKind.CUSTOMER_COMMUNICATION:
        challenge_result = process_forwarding_challenges(
            team_id=config.team_id,
            channel=config,
            capture_address=email.capture_address,
            challenge_tokens=email.forwarding_challenge_tokens,
        )
        if challenge_result != ForwardingChallengeResult.NOT_CHALLENGE:
            logger.info(
                "customer_email_forwarding_challenge_processed",
                team_id=config.team_id,
                config_id=str(config.id),
                result=challenge_result,
            )
            return

        if config.connection_status == EmailChannelConnectionStatus.PENDING_CONFIRMATION:
            captured = capture_google_forwarding_confirmation(
                team_id=config.team_id,
                channel=config,
                email=email,
            )
            logger.info(
                "customer_email_confirmation_candidate_processed",
                team_id=config.team_id,
                config_id=str(config.id),
                captured=captured,
            )
            return
        if config.connection_status != EmailChannelConnectionStatus.ACTIVE:
            return

        try:
            result = ingest_customer_email(
                team_id=config.team_id,
                channel=config,
                email=email,
                direction=EmailThreadMessageDirection.INBOUND,
            )
        except ValueError as error:
            # A misconfigured channel (e.g. a dangling owner) can't be fixed by redelivery, so log
            # and ack rather than raise into a Mailgun retry loop.
            logger.warning(
                "customer_email_channel_misconfigured",
                team_id=config.team_id,
                config_id=str(config.id),
                error=str(error),
            )
            return
        logger.info(
            "customer_email_inbound_processed",
            team_id=config.team_id,
            config_id=str(config.id),
            thread_id=str(result.thread_id),
            message_id=str(result.message_id),
            created=result.created,
        )
        return

    _process_support_email(config=config, inbound_token=inbound_token, email=email)


def accept_mailgun_captured_message(delivery: WebhookDelivery) -> None:
    """The catch-all route serves both directions, so the recipient picks the handler."""
    if _is_outbound_capture_recipient(MailgunRequest(delivery).POST.get("recipient", "")):
        accept_mailgun_outbound_message(delivery)
        return
    accept_mailgun_inbound_message(delivery)
