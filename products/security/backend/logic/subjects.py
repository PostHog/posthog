"""Who or what a decision is about, normalized once per decision."""

import uuid
import ipaddress
import dataclasses
from collections.abc import Iterable

import idna

from posthog.dataclasses import frozen

# Gmail ignores dots in the local part, so one mailbox has many spellings.
DOT_INSENSITIVE_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

# SMTP caps a deliverable address at 254 characters. Longer input is refused so the domain suffix expansion stays small.
MAX_ADDRESS_LENGTH = 254

LOOKALIKE_DOTS = "\u3002\uff0e\uff61\ufe52\u2024"
HIDDEN_CHARACTERS = "\u00ad\u200b\u200c\u200d\u2060\ufeff"
_FOLD_LOOKALIKES = str.maketrans(dict.fromkeys(LOOKALIKE_DOTS, ".") | dict.fromkeys(HIDDEN_CHARACTERS, None))
_IDNA_DOTS = str.maketrans("。．｡", "...")


@frozen
class Subject:
    email: str | None = None
    email_root: str | None = None
    domain: str | None = None
    user_uuid: str | None = None
    organization_ids: frozenset[str] = frozenset()
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    lookalike: "Subject | None" = None


def fold_lookalikes(value: str) -> str:
    return value.translate(_FOLD_LOOKALIKES)


def fold_email_root(address: str) -> str | None:
    """The mailbox an address delivers to: the +suffix dropped, and Gmail's dots removed."""
    local, at, domain = address.strip().lower().rpartition("@")
    if not at or not local or not domain:
        return None
    root_local = local.split("+", 1)[0]
    if not root_local:
        return None
    if domain in DOT_INSENSITIVE_DOMAINS:
        return f"{root_local.replace('.', '')}@gmail.com"
    return f"{root_local}@{domain}"


def _canonical_uuid(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        return None


def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _normalize_address(address: str, *, preserve_domain_case: bool) -> str:
    local, at, domain = address.strip().rpartition("@")
    return f"{local.lower()}@{domain}" if preserve_domain_case and at else address.strip().lower()


def normalize_subject(
    *,
    email: str | None = None,
    domain: str | None = None,
    user_uuid: str | None = None,
    organization_ids: Iterable[str] = (),
    ip: str | None = None,
    preserve_domain_case: bool = False,
) -> Subject:
    address = _normalize_address(email or "", preserve_domain_case=preserve_domain_case) or None
    if address and len(address) > MAX_ADDRESS_LENGTH:
        address = None
    if address:
        subject_domain = address.rpartition("@")[2] or None
    else:
        subject_domain = (domain or "").strip().removeprefix("@") or None
        if subject_domain and not preserve_domain_case:
            subject_domain = subject_domain.lower()
    if subject_domain and len(subject_domain) > MAX_ADDRESS_LENGTH:
        subject_domain = None
    subject = Subject(
        email=address,
        email_root=fold_email_root(address) if address else None,
        domain=subject_domain,
        user_uuid=_canonical_uuid(user_uuid),
        organization_ids=frozenset(filter(None, (_canonical_uuid(org) for org in organization_ids))),
        ip=_parse_ip(ip),
    )
    folded_address = fold_lookalikes(address) if address else None
    folded_domain = fold_lookalikes(subject_domain) if subject_domain else None
    if folded_address == address and folded_domain == subject_domain:
        return subject
    return dataclasses.replace(
        subject,
        lookalike=dataclasses.replace(
            subject,
            email=folded_address,
            email_root=fold_email_root(folded_address) if folded_address else None,
            domain=folded_domain or None,
        ),
    )


def _ascii_label(label: str) -> str:
    try:
        return idna.encode(label, uts46=True, transitional=False, std3_rules=True).decode("ascii")
    except idna.IDNAError:
        return label.encode("idna").decode("ascii").lower()


def ascii_domain(domain: str) -> str:
    normalized = domain.translate(_IDNA_DOTS)
    without_root_dot = normalized[:-1] if normalized.endswith(".") else normalized
    if len(without_root_dot) > 253:
        raise ValueError("Domain too long")
    labels = normalized.split(".")
    name = ".".join(_ascii_label(label) for label in labels).encode("idna").decode("ascii").removesuffix(".")
    if len(name) > 253:
        raise ValueError("Domain too long")
    return name


def _unicode_label(label: str) -> str:
    try:
        return idna.decode(label)
    except idna.IDNAError:
        return label.encode("ascii").decode("idna")


def unicode_domain(domain: str) -> str:
    return ".".join(_unicode_label(label) if label.lower().startswith("xn--") else label for label in domain.split("."))


def idna_subject_variants(subject: Subject) -> list[Subject]:
    if subject.domain is None:
        return [subject]
    ascii_name = ascii_domain(subject.domain)
    unicode_name = ".".join(_unicode_label(label) for label in ascii_name.split("."))
    folded_name = fold_lookalikes(unicode_name)
    variants = [subject]
    for domain in dict.fromkeys((ascii_name, unicode_name, folded_name, ascii_domain(folded_name))):
        if domain == subject.domain:
            continue
        address = f"{subject.email.rpartition('@')[0]}@{domain}" if subject.email else None
        variants.append(
            dataclasses.replace(
                subject,
                domain=domain,
                email=address,
                email_root=fold_email_root(address) if address else None,
            )
        )
    return variants
