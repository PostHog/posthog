"""Compares the Django view of integration rows with the credentials service view of the same read.

Pure: no I/O, no logging and no metrics. The caller reads both sides, builds `Expected` and
`Observed` rows, and counts the outcome. A result holds field and key names, never a value.

Values compare by `content_digest`, keyed by a new random salt for each compare. The digest uses the
JavaScript number rules of the service, so `1` and `1.0` are equal and `True` and `1` are not.
"""

import secrets as secrets_module
from collections.abc import Collection, Mapping, Sequence
from dataclasses import field
from datetime import datetime
from enum import Enum, StrEnum
from typing import Any, Literal

from posthog.dataclasses import frozen
from posthog.integrations.mirror.canonical import DigestParts, canonical_json, content_digest
from posthog.integrations.shadow.outcomes import ShadowOutcome

SALT_BYTES = 32

# Secret keys that `resolve` never returns, by auth type. Keep in sync with `exposedCredentials` in
# services/credentials-service/src/integrations/record.ts.
_HIDDEN_SECRET_KEYS: frozenset[str] = frozenset({"refresh_token"})
_HIDDEN_OAUTH_SECRET_KEYS: frozenset[str] = _HIDDEN_SECRET_KEYS | {"client_secret"}

_METADATA_FIELDS = ("team_id", "kind", "auth_type", "created_by_id", "display_name", "created_at")

# A list result takes the first outcome of this tuple that any record or list check gives.
_PRECEDENCE = (
    ShadowOutcome.MISMATCH,
    ShadowOutcome.MISSING_IN_SERVICE,
    ShadowOutcome.EXTRA_IN_SERVICE,
    ShadowOutcome.SERVICE_AHEAD,
    ShadowOutcome.SERVICE_BEHIND,
    ShadowOutcome.EXCLUDED_LOSSY_NUMBER,
    ShadowOutcome.UNREADABLE,
    ShadowOutcome.MATCH,
)


class NotFound(Enum):
    """The read raised `IntegrationNotFound`."""

    NOT_FOUND = "not_found"


NOT_FOUND = NotFound.NOT_FOUND


class Reason(StrEnum):
    EQUAL = "equal"
    BOTH_NOT_FOUND = "both_not_found"
    MISSING_IN_SERVICE = "missing_in_service"
    EXTRA_IN_SERVICE = "extra_in_service"
    OTHER_ROW = "other_row"
    SERVICE_BEHIND = "service_behind"
    SERVICE_AHEAD = "service_ahead"
    BOTH_UNREADABLE = "both_unreadable"
    UNREADABLE_IN_DJANGO = "unreadable_in_django"
    UNREADABLE_IN_SERVICE = "unreadable_in_service"
    LOSSY_NUMBER = "lossy_number"
    LOSSY_NUMBER_IN_SERVICE = "lossy_number_in_service"
    METADATA = "metadata"
    EXTRA_SECRET_KEYS = "extra_secret_keys"
    MISSING_SECRET_KEYS = "missing_secret_keys"
    CONTENT = "content"
    DUPLICATE_IDS = "duplicate_ids"
    ORDER = "order"
    VALUE = "value"


@frozen
class Expected:
    """One row as Django reads it."""

    id: int
    team_id: int
    kind: str
    external_id: str | None
    errors: str
    created_by_id: int | None
    created_at: datetime
    auth_type: str
    display_name: str
    config: Mapping[str, Any] = field(repr=False)
    secrets: Mapping[str, Any] = field(repr=False)
    row_version: int | None
    # True when Django holds ciphertext it cannot decrypt in any secret key.
    unreadable: bool = False


@frozen
class Observed:
    """One row as the credentials service returns it. `secrets` holds only the keys `resolve` exposes."""

    id: int
    team_id: int
    kind: str
    external_id: str | None
    errors: str
    created_by_id: int | None
    created_at: datetime
    auth_type: str
    display_name: str
    config: Mapping[str, Any] = field(repr=False)
    secrets: Mapping[str, Any] = field(repr=False)
    source_version: int | None
    # True when the service answers `unreadable_secret` for the row.
    unreadable: bool = False


@frozen
class Comparison:
    outcome: ShadowOutcome
    reason: Reason
    # Names of the fields, config keys or secret keys that differ. Never a value.
    fields: tuple[str, ...] = ()


@frozen
class RecordComparison:
    id: int
    kind: str
    outcome: ShadowOutcome
    reason: Reason
    fields: tuple[str, ...] = ()


@frozen
class RowsComparison:
    outcome: ShadowOutcome
    reason: Reason
    fields: tuple[str, ...]
    # One entry for each row on either side after the kind filter, in Django order, then extra service rows.
    records: tuple[RecordComparison, ...]


_MATCH = Comparison(outcome=ShadowOutcome.MATCH, reason=Reason.EQUAL)


def new_salt() -> bytes:
    return secrets_module.token_bytes(SALT_BYTES)


def has_lossy_number(row: Expected | Observed) -> bool:
    """True when the config or secrets hold a value that a JSON number cannot carry exactly, such as an integer above 2**53.

    The service parses numbers as doubles, so it would round such a value and a compare would report a false mismatch.
    """
    try:
        canonical_json({"config": dict(row.config), "secrets": dict(row.secrets)})
    except ValueError:
        return True
    return False


def compare_record(
    expected: Expected | Literal[NotFound.NOT_FOUND],
    observed: Observed | Literal[NotFound.NOT_FOUND],
    *,
    salt: bytes | None = None,
) -> Comparison:
    """Compares the result of one single-row read: presence, version, unreadable, metadata, then content."""
    if expected is NOT_FOUND:
        if observed is NOT_FOUND:
            return Comparison(outcome=ShadowOutcome.MATCH, reason=Reason.BOTH_NOT_FOUND)
        return Comparison(outcome=ShadowOutcome.EXTRA_IN_SERVICE, reason=Reason.EXTRA_IN_SERVICE)
    if observed is NOT_FOUND:
        return Comparison(outcome=ShadowOutcome.MISSING_IN_SERVICE, reason=Reason.MISSING_IN_SERVICE)
    if expected.id != observed.id:
        return Comparison(outcome=ShadowOutcome.MISMATCH, reason=Reason.OTHER_ROW, fields=("id",))
    return _compare_found(expected, observed, salt if salt is not None else new_salt())


def compare_rows(
    expected: Sequence[Expected],
    observed: Sequence[Observed],
    *,
    enrolled_kinds: Collection[str] | None = None,
    salt: bytes | None = None,
) -> RowsComparison:
    """Compares the result of a list read: the id set, each row, then the order.

    Give `enrolled_kinds` when the read covers every kind. Rows of other kinds then leave both sides first.
    """
    if enrolled_kinds is not None:
        expected = [row for row in expected if row.kind in enrolled_kinds]
        observed = [row for row in observed if row.kind in enrolled_kinds]
    salt = salt if salt is not None else new_salt()

    list_checks: list[Comparison] = []
    duplicates = _duplicate_ids(expected) | _duplicate_ids(observed)
    if duplicates:
        list_checks.append(
            Comparison(
                outcome=ShadowOutcome.MISMATCH,
                reason=Reason.DUPLICATE_IDS,
                fields=tuple(str(row_id) for row_id in sorted(duplicates)),
            )
        )

    observed_by_id = {row.id: row for row in observed}
    expected_ids = {row.id for row in expected}
    records: list[RecordComparison] = []
    for row in expected:
        found = observed_by_id.get(row.id)
        comparison = (
            Comparison(outcome=ShadowOutcome.MISSING_IN_SERVICE, reason=Reason.MISSING_IN_SERVICE)
            if found is None
            else _compare_found(row, found, salt)
        )
        records.append(_for_row(row.id, row.kind, comparison))
    for extra in observed:
        if extra.id not in expected_ids:
            records.append(
                _for_row(
                    extra.id,
                    extra.kind,
                    Comparison(outcome=ShadowOutcome.EXTRA_IN_SERVICE, reason=Reason.EXTRA_IN_SERVICE),
                )
            )

    shared_ids = expected_ids & observed_by_id.keys()
    if not duplicates and [row.id for row in expected if row.id in shared_ids] != [
        row.id for row in observed if row.id in shared_ids
    ]:
        list_checks.append(Comparison(outcome=ShadowOutcome.MISMATCH, reason=Reason.ORDER))

    deciding = _MATCH
    candidates: list[Comparison | RecordComparison] = [*list_checks, *records]
    for candidate in candidates:
        if _PRECEDENCE.index(candidate.outcome) < _PRECEDENCE.index(deciding.outcome):
            deciding = Comparison(outcome=candidate.outcome, reason=candidate.reason, fields=candidate.fields)
    return RowsComparison(
        outcome=deciding.outcome, reason=deciding.reason, fields=deciding.fields, records=tuple(records)
    )


def compare_value(expected: bool | int, observed: bool | int) -> Comparison:
    """Compares the result of `exists` or `count`."""
    # `True == 1` in Python, so a bool and an int must not pass as equal.
    if type(expected) is type(observed) and expected == observed:
        return _MATCH
    return Comparison(outcome=ShadowOutcome.MISMATCH, reason=Reason.VALUE)


def _compare_found(expected: Expected, observed: Observed, salt: bytes) -> Comparison:
    if has_lossy_number(expected):
        return Comparison(outcome=ShadowOutcome.EXCLUDED_LOSSY_NUMBER, reason=Reason.LOSSY_NUMBER)

    if expected.row_version is not None and observed.source_version is not None:
        if observed.source_version < expected.row_version:
            return Comparison(outcome=ShadowOutcome.SERVICE_BEHIND, reason=Reason.SERVICE_BEHIND)
        if observed.source_version > expected.row_version:
            return Comparison(outcome=ShadowOutcome.SERVICE_AHEAD, reason=Reason.SERVICE_AHEAD)

    if expected.unreadable and observed.unreadable:
        return Comparison(outcome=ShadowOutcome.UNREADABLE, reason=Reason.BOTH_UNREADABLE)
    if expected.unreadable or observed.unreadable:
        reason = Reason.UNREADABLE_IN_DJANGO if expected.unreadable else Reason.UNREADABLE_IN_SERVICE
        return Comparison(outcome=ShadowOutcome.MISMATCH, reason=reason)

    differing = tuple(name for name in _METADATA_FIELDS if _metadata(expected, name) != _metadata(observed, name))
    if differing:
        return Comparison(outcome=ShadowOutcome.MISMATCH, reason=Reason.METADATA, fields=differing)

    return _compare_content(expected, observed, salt)


def _compare_content(expected: Expected, observed: Observed, salt: bytes) -> Comparison:
    extra_keys = observed.secrets.keys() - expected.secrets.keys()
    if extra_keys:
        return Comparison(
            outcome=ShadowOutcome.MISMATCH, reason=Reason.EXTRA_SECRET_KEYS, fields=_secret_names(extra_keys)
        )
    hidden = _HIDDEN_OAUTH_SECRET_KEYS if expected.auth_type == "oauth" else _HIDDEN_SECRET_KEYS
    missing_keys = expected.secrets.keys() - observed.secrets.keys() - hidden
    if missing_keys:
        return Comparison(
            outcome=ShadowOutcome.MISMATCH, reason=Reason.MISSING_SECRET_KEYS, fields=_secret_names(missing_keys)
        )

    exposed = {key: value for key, value in expected.secrets.items() if key in observed.secrets}
    try:
        if _digest(salt, expected, exposed) == _digest(salt, observed, observed.secrets):
            return _MATCH
        differing = _differing_parts(salt, expected, exposed, observed)
    except ValueError:
        # The Django row passed the lossy check, so only the service side holds the value. The rows differ.
        return Comparison(
            outcome=ShadowOutcome.MISMATCH, reason=Reason.LOSSY_NUMBER_IN_SERVICE, fields=_lossy_parts(observed)
        )
    return Comparison(outcome=ShadowOutcome.MISMATCH, reason=Reason.CONTENT, fields=differing)


def _differing_parts(
    salt: bytes, expected: Expected, exposed: Mapping[str, Any], observed: Observed
) -> tuple[str, ...]:
    differing: list[str] = []
    if _part_digest(salt, errors=expected.errors) != _part_digest(salt, errors=observed.errors):
        differing.append("errors")
    if _part_digest(salt, external_id=expected.external_id) != _part_digest(salt, external_id=observed.external_id):
        differing.append("external_id")
    differing.extend(f"config.{key}" for key in _differing_keys(salt, expected.config, observed.config))
    differing.extend(f"secrets.{key}" for key in _differing_keys(salt, exposed, observed.secrets))
    return tuple(differing)


def _lossy_parts(row: Observed) -> tuple[str, ...]:
    parts = [("config", key, value) for key, value in row.config.items()]
    parts.extend(("secrets", key, value) for key, value in row.secrets.items())
    lossy: list[str] = []
    for prefix, key, value in parts:
        try:
            canonical_json(value)
        except ValueError:
            lossy.append(f"{prefix}.{key}")
    return tuple(sorted(lossy))


def _differing_keys(salt: bytes, left: Mapping[str, Any], right: Mapping[str, Any]) -> list[str]:
    return sorted(
        key
        for key in left.keys() | right.keys()
        if key not in left
        or key not in right
        or _part_digest(salt, config={key: left[key]}) != _part_digest(salt, config={key: right[key]})
    )


def _digest(salt: bytes, row: Expected | Observed, secrets: Mapping[str, Any]) -> str:
    return content_digest(
        salt,
        DigestParts(
            config=row.config,
            errors=row.errors,
            external_id=row.external_id,
            sensitive_config=secrets,
            unreadable_keys=(),
        ),
    )


def _part_digest(
    salt: bytes, *, config: Mapping[str, Any] | None = None, errors: str = "", external_id: str | None = None
) -> str:
    return content_digest(
        salt,
        DigestParts(
            config=config or {}, errors=errors, external_id=external_id, sensitive_config={}, unreadable_keys=()
        ),
    )


def _metadata(row: Expected | Observed, name: str) -> object:
    value = getattr(row, name)
    if name == "created_at":
        # The service stores milliseconds. Postgres stores microseconds.
        return value.replace(microsecond=value.microsecond // 1000 * 1000)
    return value


def _secret_names(keys: Collection[str]) -> tuple[str, ...]:
    return tuple(f"secrets.{key}" for key in sorted(keys))


def _duplicate_ids(rows: Sequence[Expected] | Sequence[Observed]) -> set[int]:
    seen: set[int] = set()
    duplicates: set[int] = set()
    for row in rows:
        (duplicates if row.id in seen else seen).add(row.id)
    return duplicates


def _for_row(row_id: int, kind: str, comparison: Comparison) -> RecordComparison:
    return RecordComparison(
        id=row_id, kind=kind, outcome=comparison.outcome, reason=comparison.reason, fields=comparison.fields
    )
