"""Decode the JSON commands accepted by the topic API before applying any edits."""

import re
import math
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from django.core.serializers.json import DjangoJSONEncoder

from rest_framework.exceptions import ValidationError

type Decoder = Callable[[Any], Any]
_MISSING = object()


def text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValidationError("Expected a string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError("Expected valid Unicode text.") from exc
    return value


def identifier(value: Any) -> str:
    if isinstance(value, UUID):
        return str(value)
    try:
        return str(UUID(text(value)))
    except ValueError as exc:
        raise ValidationError("Expected an ID.") from exc


_TIMESTAMP = re.compile(r"(\d{4}-\d\d-\d\d)[Tt ](\d\d:\d\d:\d\d)(?:\.(\d+))?([Zz]|[+-]\d\d:\d\d)", re.ASCII)


def timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        value = DjangoJSONEncoder().default(value)
    match = _TIMESTAMP.fullmatch(text(value))
    if not match:
        raise ValidationError("Expected a timestamp with a time zone.")
    day, clock, fraction, offset = match.groups()
    try:
        instant = datetime.fromisoformat(f"{day}T{clock}")
        zone = UTC
        if offset.upper() != "Z":
            hours, minutes = int(offset[1:3]), int(offset[4:])
            if minutes >= 60:
                raise ValueError
            zone = timezone(timedelta(hours=hours, minutes=minutes) * (1 if offset[0] == "+" else -1))
        utc = instant.replace(tzinfo=zone).astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValidationError("Invalid timestamp.") from exc
    digits = (fraction or "")[:9].rstrip("0")
    suffix = "." + digits.ljust((len(digits) + 2) // 3 * 3, "0") if digits else ""
    return utc.isoformat(timespec="seconds")[:-6] + suffix + "Z"


def flag(value: Any) -> bool:
    if type(value) is not bool:
        raise ValidationError("Expected a boolean.")
    return value


def unsigned(value: Any) -> int:
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValidationError("Expected an unsigned 64-bit integer.")
    return value


def number(value: Any) -> float:
    if type(value) not in (int, float):
        raise ValidationError("Expected a finite number.")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValidationError("Expected a finite number.") from exc
    if not math.isfinite(result):
        raise ValidationError("Expected a finite number.")
    return result


def bounded_text(value: Any, limit: int) -> str:
    result = text(value).strip()
    if not result or len(result) > limit or "\x00" in result:
        raise ValidationError(f"Enter text between 1 and {limit} characters.")
    return result


def weekly_budget(value: Any) -> float | None:
    if value is None:
        return None
    amount = number(value)
    if amount < 1:
        raise ValidationError("Enter a weekly budget of at least $1, or choose Unlimited.")
    return amount


def mapping(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValidationError("Expected an object.")
    return value


def fields(**schema: Decoder) -> Decoder:
    def decode(value: Any) -> dict:
        data = mapping(value)
        result = {}
        for key, decoder in schema.items():
            raw = data.get(key, _MISSING)
            try:
                decoded = decoder(raw)
            except ValidationError:
                if raw is _MISSING:
                    raise ValidationError("A required value is missing.") from None
                raise
            if decoded is not _MISSING:
                result[key] = decoded
        return result

    return decode


def nullable(decoder: Decoder, *, omit: bool = False) -> Decoder:
    def decode(value: Any) -> Any:
        if value is None or value is _MISSING:
            return _MISSING if omit else None
        return decoder(value)

    return decode


def default(decoder: Decoder, fallback: Any) -> Decoder:
    return lambda value: deepcopy(fallback) if value is _MISSING else decoder(value)


def many(decoder: Decoder) -> Decoder:
    def decode(value: Any) -> list:
        if not isinstance(value, list):
            raise ValidationError("Expected a list.")
        return [decoder(item) for item in value]

    return decode


def variants(*names: str, **payloads: Decoder) -> Decoder:
    def decode(value: Any) -> Any:
        if isinstance(value, str) and value in names:
            return value
        if isinstance(value, dict) and len(value) == 1:
            name, payload = next(iter(value.items()))
            if name in payloads:
                return {name: payloads[name](payload)}
            if name in names and payload is None:
                return name
        raise ValidationError("This value is not one of the supported options.")

    return decode


watch = fields(id=identifier, connection=text, kind=text, key=text, label=text)
origin = fields(
    connection=text, channel=text, external_id=nullable(text), thread_hint=nullable(text), author=text, at=timestamp
)
provenance = fields(
    origin=nullable(origin, omit=True),
    author=text,
    via=text,
    at=timestamp,
    thread=nullable(identifier),
    source=nullable(fields(url=text, label=text, message_id=nullable(identifier, omit=True)), omit=True),
    fact_origin=nullable(variants("owner_said", "data"), omit=True),
)
fact = fields(
    id=identifier,
    text=text,
    provenance=provenance,
    superseded_by=nullable(identifier),
    invalidated_by=nullable(identifier, omit=True),
    withdrawn_at=nullable(timestamp, omit=True),
)
effect = variants(Allow=text, Ask=text, Deny=text, Skip=fields(connection=nullable(text), channel=nullable(text)))
rule = fields(id=identifier, text=text, effect=effect, from_task=nullable(identifier), created_at=timestamp)
suggestion = variants(
    "AnswerInChat",
    "Investigate",
    "Leave",
    SortAgain=fields(message=identifier),
    DraftReply=fields(draft=text, task_title=text),
    MakeTask=fields(title=text),
    AcceptEvidence=fields(message=identifier, task=nullable(identifier), fact=nullable(text)),
    LinkRepository=fields(repository=text, previous=nullable(identifier)),
    ChooseFileRevision=fields(path=text, current=unsigned, candidate=unsigned, use_candidate=flag),
    ResolveFacts=fields(
        changed=identifier,
        other=identifier,
        resolution=variants("KeepChanged", "KeepExisting", "KeepBoth", "KeepDependent", "RetireDependent"),
    ),
)
creation = fields(name=text, mission=text, weekly_usd=nullable(weekly_budget, omit=True))
COMMANDS = {
    "CreateTopic": creation,
    "CreateTopicWithoutSort": creation,
    "RenameTopic": fields(name=text),
    "SetTopicIcon": fields(icon=fields(hedgehog=text, color=text)),
    "ArchiveTopic": fields(),
    "UnarchiveTopic": fields(),
    "DeleteTopic": fields(),
    "DeleteTask": fields(task=identifier),
    "ArchiveThread": fields(thread=identifier),
    "MarkVisited": fields(),
    "DeleteFile": fields(path=text),
    "RestoreFact": fields(fact=identifier),
    "RestoreRule": fields(rule=identifier),
    "SetReportVerdict": fields(thread=identifier, outcome=nullable(variants("Resolved", "Dismissed")), reason=text),
    "AddConfiguredTask": fields(
        start=default(flag, True),
        id=identifier,
        title=text,
        model=nullable(text, omit=True),
        reasoning_effort=nullable(text, omit=True),
        instructions=nullable(text, omit=True),
        billing=nullable(text, omit=True),
        untitled=default(flag, False),
        by_agent=default(flag, False),
    ),
    "Answer": fields(
        thread=identifier, expected_review=nullable(unsigned, omit=True), suggestion=suggestion, task_id=identifier
    ),
    "Approve": fields(
        task=identifier,
        expected_review=nullable(unsigned, omit=True),
        edited_draft=nullable(text),
        always=flag,
        rule_id=identifier,
    ),
    "DeclineFollowUp": fields(task=identifier, expected_review=unsigned),
    "SendBack": fields(task=identifier, expected_review=nullable(unsigned, omit=True), note=text),
    "CancelRun": fields(task=identifier),
    "MoveTask": fields(task=identifier, column=variants("Todo", "InProgress", "NeedsYou", "Done")),
    "StartTask": fields(task=identifier),
    "StartTaskWithInput": fields(task=identifier, message=text, model=nullable(text)),
    "SetMission": fields(mission=text, expected=nullable(text, omit=True)),
    "AddGoal": fields(
        text=lambda value: bounded_text(value, 500),
        insight_short_id=lambda value: bounded_text(value, 12),
        role=variants("primary", "secondary"),
        better_when=variants("up", "down"),
        period=nullable(variants("day", "week", "month"), omit=True),
    ),
    "SetGoalInsight": fields(goal=identifier, insight_short_id=lambda value: bounded_text(value, 12)),
    "EditGoal": fields(
        goal=identifier,
        text=lambda value: bounded_text(value, 500),
        insight_short_id=lambda value: bounded_text(value, 12),
        better_when=variants("up", "down"),
        period=nullable(variants("day", "week", "month"), omit=True),
    ),
    "DismissGoalRhythm": fields(goal=identifier),
    "SetGoalDirection": fields(goal=identifier, better_when=variants("up", "down")),
    "SetGoalRole": fields(goal=identifier, role=variants("primary", "secondary")),
    "SetGoalRhythm": fields(goal=identifier, period=variants("day", "week", "month")),
    "AcceptGoalBaseline": fields(goal=identifier),
    "ApproveProposal": fields(proposal=identifier),
    "DeclineProposal": fields(proposal=identifier),
    "StoreGoalChecks": fields(
        measurements=many(
            fields(goal=identifier, update=mapping, replace_trigger=flag, trigger=nullable(mapping, omit=True))
        )
    ),
    "RemoveGoal": fields(goal=identifier, promote=nullable(identifier, omit=True)),
    "SetBudget": fields(weekly_usd=weekly_budget),
    "SetPermission": fields(
        key=lambda value: bounded_text(value, 120),
        value=variants("Allow", "Ask", "Deny"),
        detail=nullable(many(text), omit=True),
        by_agent=default(flag, False),
    ),
    "SetPostHogChanges": fields(posthog_changes=variants("ask_first", "allow_all")),
    "AddRule": fields(rule=rule),
    "RemoveRule": fields(rule=identifier),
    "AddContextSource": fields(source=watch, by_agent=default(flag, False)),
    "RemoveContextSource": fields(source=identifier),
    "ReceiveReport": fields(
        thread=identifier,
        message=identifier,
        report_id=text,
        title=text,
        summary=text,
        url=text,
        at=timestamp,
        chat=default(flag, False),
    ),
    "MarkSeen": fields(thread=identifier),
    "AddFact": fields(fact=fact),
    "RemoveFact": fields(fact=identifier),
    "Chat": fields(
        message_id=identifier,
        text=text,
        task_id=identifier,
        queue=default(flag, False),
        need_id=nullable(identifier, omit=True),
    ),
    "ResolveNeed": fields(
        need_id=identifier,
        option=text,
        text=nullable(text, omit=True),
        model=nullable(text, omit=True),
        weekly_usd=nullable(weekly_budget, omit=True),
    ),
    "DeferNeed": fields(need_id=identifier),
    "WithdrawNeed": fields(need_id=identifier, reason=lambda value: bounded_text(value, 200)),
    "StopWork": fields(task=nullable(identifier, omit=True)),
    "SetRoutine": fields(
        routine=fields(
            id=text,
            name=text,
            trigger=text,
            backend=text,
            external_id=text,
            enabled=default(flag, True),
        )
    ),
}


def command(value: Any) -> dict:
    data = mapping(value)
    if "kind" not in data:
        raise ValidationError("A required value is missing.")
    kind = text(data["kind"])
    if kind not in COMMANDS:
        raise ValidationError("This change is not supported. Update the app and try again.")
    return {"kind": kind, **COMMANDS[kind](data)}


envelope = fields(id=identifier, topic=identifier, issued_at=timestamp, command=command)
