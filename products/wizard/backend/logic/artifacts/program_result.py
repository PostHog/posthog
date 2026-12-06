import re
import json
import math
from typing import Any

from posthog.dataclasses import frozen

from products.wizard.backend.facade.contracts import WizardSpendRange
from products.wizard.backend.logic.artifacts.config import (
    MAX_RESULT_BILLING_TYPE_LENGTH,
    MAX_RESULT_TITLE_LENGTH,
    RESULT_FILE_VERSION,
)

# The field names and values match the Wizard's `publish_result` schema, which is the wire format.
_RESULT_FIELDS = frozenset(
    {"version", "notebook_short_id", "dashboard_ids", "insight_ids", "savings", "value_items", "checks_passed"}
)
_SAVING_FIELDS = frozenset(
    {"id", "title", "billing_type", "unit", "before", "after", "evidence", "tradeoff", "effort", "fixed_in"}
)
SAVING_EFFORTS = frozenset({"code", "setting", "billing"})
SAVING_FIX_LOCATIONS = frozenset({"pr", "notebook"})
FIXED_IN_PULL_REQUEST = "pr"


class InvalidProgramResultError(ValueError):
    pass


@frozen
class SavingClaim:
    """One change the agent sized: the billable volume a month before it and the range expected after."""

    id: str
    title: str
    billing_type: str
    unit: str
    volume_before: float
    volume_after: WizardSpendRange
    evidence: str
    tradeoff: str
    effort: str
    fixed_in: str

    @property
    def volume_removed(self) -> WizardSpendRange:
        # The smallest removal comes from the highest expected volume after the change.
        return WizardSpendRange(
            low=self.volume_before - self.volume_after.high,
            high=self.volume_before - self.volume_after.low,
        )


@frozen
class ProgramResult:
    """What a program wrote to its result file: the notebook it made and the savings it sized."""

    notebook_short_id: str
    dashboard_ids: tuple[int, ...]
    insight_ids: tuple[int, ...]
    savings: tuple[SavingClaim, ...]


def parse_program_result(raw: bytes) -> ProgramResult:
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        # Nesting deep enough to exhaust the stack is a bad file, not a bad run.
        raise InvalidProgramResultError("The result file is not valid JSON") from error

    if not isinstance(decoded, dict) or not set(decoded).issubset(_RESULT_FIELDS):
        raise InvalidProgramResultError("The result file has unknown fields")
    if decoded.get("version") != RESULT_FILE_VERSION:
        raise InvalidProgramResultError("The result file has an unsupported version")

    savings = decoded.get("savings", [])
    if not isinstance(savings, list):
        raise InvalidProgramResultError("Invalid savings list")

    claims = tuple(_parse_saving(saving) for saving in savings)
    if len({claim.id for claim in claims}) != len(claims):
        raise InvalidProgramResultError("Saving ids must be unique")

    return ProgramResult(
        notebook_short_id=_short_id(decoded.get("notebook_short_id")),
        dashboard_ids=_ids(decoded.get("dashboard_ids", [])),
        insight_ids=_ids(decoded.get("insight_ids", [])),
        savings=claims,
    )


def _parse_saving(value: Any) -> SavingClaim:
    if not isinstance(value, dict) or set(value) != _SAVING_FIELDS:
        raise InvalidProgramResultError("Invalid saving")

    after = value["after"]
    if not isinstance(after, dict) or set(after) != {"low", "high"}:
        raise InvalidProgramResultError("Invalid saving range")
    if not _is_one_of(value["effort"], SAVING_EFFORTS) or not _is_one_of(value["fixed_in"], SAVING_FIX_LOCATIONS):
        raise InvalidProgramResultError("Invalid saving")

    before = _number(value["before"])
    try:
        volume_after = WizardSpendRange(low=_number(after["low"]), high=_number(after["high"]))
    except ValueError as error:
        raise InvalidProgramResultError("Invalid saving range") from error

    if volume_after.high > before:
        raise InvalidProgramResultError("A saving cannot raise volume")

    return SavingClaim(
        id=_text(value["id"]),
        title=_text(value["title"], max_length=MAX_RESULT_TITLE_LENGTH),
        billing_type=_text(value["billing_type"], max_length=MAX_RESULT_BILLING_TYPE_LENGTH),
        unit=_text(value["unit"]),
        volume_before=before,
        volume_after=volume_after,
        evidence=_text(value["evidence"]),
        tradeoff=_text(value["tradeoff"]),
        effort=value["effort"],
        fixed_in=value["fixed_in"],
    )


def _is_one_of(value: Any, allowed: frozenset[str]) -> bool:
    # A list or dict in the field is unhashable, and `in` would raise instead of refusing it.
    return isinstance(value, str) and value in allowed


def _text(value: Any, *, max_length: int | None = None) -> str:
    # Limits match the Wizard's `publish_result` schema, so nothing it accepts is refused here.
    if not isinstance(value, str) or not value.strip() or (max_length is not None and len(value) > max_length):
        raise InvalidProgramResultError("Invalid text field")
    # JSON escapes let through a NUL and a lone surrogate, and PostgreSQL's jsonb stores neither.
    if "\x00" in value:
        raise InvalidProgramResultError("Invalid text field")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidProgramResultError("Invalid text field") from error
    return value.strip()


# Notebook short ids are generated server-side as alphanumeric characters, and the id is
# interpolated into a request path by the frontend, so nothing else may pass.
_SHORT_ID = re.compile(r"^[A-Za-z0-9]{1,12}$")


def _short_id(value: Any) -> str:
    if not isinstance(value, str) or not _SHORT_ID.fullmatch(value):
        raise InvalidProgramResultError("Invalid notebook id")
    return value


def _number(value: Any) -> float:
    # bool is an int subclass, and a JSON true must not pass as a volume.
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise InvalidProgramResultError("Invalid number")
    # json.loads returns integers of any size and accepts Infinity, and neither prices.
    try:
        number = float(value)
    except OverflowError as error:
        raise InvalidProgramResultError("Invalid number") from error
    if not math.isfinite(number):
        raise InvalidProgramResultError("Invalid number")
    return number


def _ids(value: Any) -> tuple[int, ...]:
    if not isinstance(value, list):
        raise InvalidProgramResultError("Invalid id list")
    if not all(isinstance(item, int) and not isinstance(item, bool) and item > 0 for item in value):
        raise InvalidProgramResultError("Invalid id list")
    return tuple(dict.fromkeys(value))
