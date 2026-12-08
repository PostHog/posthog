from collections.abc import Callable
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rest_framework import serializers

from posthog.hogql.compiler.bytecode import create_bytecode
from posthog.hogql.context import HogQLContext
from posthog.hogql.parser import parse_expr

from products.workflows.backend.facade.contracts import WorkflowEditState
from products.workflows.backend.facade.validation import (
    duration_cap_error,
    duration_error,
    exceeds_unit_cap,
    is_duration,
    is_signed_duration,
)

StoredDurations = dict[str, dict[str, Any]]


def stored_durations(instance: Optional[WorkflowEditState]) -> StoredDurations:
    """
    The durations a flow's steps use, as {action id: {field: value}}, for the cap check to let through.

    Any status counts, so a disabled flow with a legacy over-cap value can be enabled again. That is
    safe because every save runs the cap check, lenient drafts included. A field the stored step does
    not use does not count, because nothing ever checked it: a fixed delay ignores its
    max_delay_duration, and a delay_until step ignores its delay_duration.
    """
    if instance is None:
        return {}
    stored: dict[str, dict[str, Any]] = {}
    for step in instance.actions or []:
        if not isinstance(step, dict) or not step.get("id"):
            continue
        config = step.get("config") or {}
        if step.get("type") == "wait_until_condition":
            field = "max_wait_duration"
        elif step.get("type") == "delay":
            field = "max_delay_duration" if config.get("delay_until") else "delay_duration"
        else:
            continue
        stored[step["id"]] = {field: config.get(field)}
    return stored


def _reject_over_cap_duration(action: dict, field: str, already_stored: dict) -> None:
    """
    Refuse a duration the executor would clamp, such as '400d' running as 365 days.

    A value the flow already stores is let through, like the other gates here, so an unrelated edit
    to a flow that holds one is not refused. Changing the value is still checked.
    """
    value = (action.get("config") or {}).get(field)
    if not exceeds_unit_cap(field, value):
        return
    if already_stored.get(action.get("id"), {}).get(field) == value:
        return
    raise serializers.ValidationError({"config": duration_cap_error(field)})


def validate_wait_timeout(data: dict, strict: bool, *, already_stored: StoredDurations) -> None:
    max_wait_duration = data.get("config", {}).get("max_wait_duration")
    # Absent or empty never reaches the parser: conditional_branch.ts skips the re-park and
    # continues to the next action, so only a value the parser sees needs the format. It does
    # not wait indefinitely, whatever the field name suggests. Test emptiness rather than
    # truthiness, because {} and [] are falsy here and truthy in the worker, which would hand
    # the parser a container and throw on every run.
    if strict and max_wait_duration not in (None, "") and not is_duration(max_wait_duration):
        raise serializers.ValidationError({"config": duration_error("max_wait_duration")})
    # Checked on lenient saves too: the builder caps the field, so only an over-cap value from
    # another client lands here, and grandfathering stored values relies on every write being checked.
    _reject_over_cap_duration(data, "max_wait_duration", already_stored)


def validate_delay(data: dict, strict: bool, *, already_stored: StoredDurations, team_id: Callable[[], int]) -> None:
    """A delay waits either a fixed span or until a date carried by the person or event, never both."""
    config = data.get("config") or {}
    delay_until = config.get("delay_until")

    if delay_until is None:
        if strict and not is_duration(config.get("delay_duration")):
            raise serializers.ValidationError({"config": duration_error("delay_duration")})
        _reject_over_cap_duration(data, "delay_duration", already_stored)
        return

    if config.get("delay_duration"):
        raise serializers.ValidationError({"config": "A delay takes either delay_duration or delay_until, not both."})
    if not isinstance(delay_until, dict):
        raise serializers.ValidationError({"config": "delay_until must be an object with an 'expression'."})

    # Client bytecode is dropped on every path, strict or not, as the executor runs whatever it finds.
    stored = {k: v for k, v in delay_until.items() if k not in ("bytecode", "bytecode_error")}
    data["config"]["delay_until"] = stored
    # Checked before the half-configured draft return, because a stored value is exempt from this check later.
    _reject_over_cap_duration(data, "max_delay_duration", already_stored)

    expression = delay_until.get("expression")
    if not isinstance(expression, str) or not expression.strip():
        if strict:
            raise serializers.ValidationError({"config": "delay_until.expression is required and must be SQL."})
        # The builder writes the mode before the date is picked, so a draft can legitimately be
        # half-configured. Nothing further is checkable without an expression.
        return

    offset = delay_until.get("offset")
    if strict and offset is not None and not is_signed_duration(offset):
        raise serializers.ValidationError(
            {
                "config": (
                    "delay_until.offset must be a duration string, optionally signed "
                    "(e.g. '-1d' for a day before the date, '2h' for two hours after)."
                )
            }
        )

    max_delay_duration = config.get("max_delay_duration")
    if strict and max_delay_duration is not None and not is_duration(max_delay_duration):
        raise serializers.ValidationError({"config": duration_error("max_delay_duration")})

    use_person_timezone = delay_until.get("use_person_timezone")
    if strict and use_person_timezone is not None and not isinstance(use_person_timezone, bool):
        # The executor only checks whether this is truthy, so a string like "no" would switch the
        # person's timezone on rather than off.
        raise serializers.ValidationError({"config": "delay_until.use_person_timezone must be true or false."})

    # An unknown zone would silently fall back to UTC in the executor, which is the wrong local day
    # for most of the world - the mistake this setting exists to prevent.
    for field in ("timezone", "fallback_timezone"):
        value = delay_until.get(field)
        if not strict or value is None:
            continue
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise serializers.ValidationError(
                {"config": f"delay_until.{field} must be an IANA timezone name, e.g. 'Europe/Berlin'."}
            )

    # Compiled here rather than trusted from the client. Compiling also surfaces a broken expression
    # at save time instead of at the first run that reaches it.
    try:
        stored["bytecode"] = create_bytecode(parse_expr(expression), context=HogQLContext(team_id=team_id())).bytecode
    except Exception as e:
        if strict:
            raise serializers.ValidationError({"config": f"delay_until.expression could not be read as SQL: {e}"})
