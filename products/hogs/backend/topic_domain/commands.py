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
        raise ValidationError("Expected a UUID.") from exc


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
                    raise ValidationError(f"missing field `{key}`") from None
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
        raise ValidationError(f"Expected one of {', '.join((*names, *payloads))}.")

    return decode


watch = fields(id=identifier, connection=text, kind=text, key=text, label=text)
watches = many(watch)
origin = fields(
    connection=text, channel=text, external_id=nullable(text), thread_hint=nullable(text), author=text, at=timestamp
)
provenance = fields(
    origin=nullable(origin, omit=True),
    author=text,
    via=text,
    at=timestamp,
    thread=nullable(identifier),
    source=nullable(fields(url=text, label=text), omit=True),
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
progress = nullable(
    variants(
        Target=fields(current=number, target=number, unit=text),
        Guardrail=fields(current=number, low=number, high=number, unit=text),
    )
)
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
creation = fields(name=text, mission=text)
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
    "DeleteFile": fields(path=text),
    "RestoreFact": fields(fact=identifier),
    "RestoreRule": fields(rule=identifier),
    "AddTask": fields(id=identifier, title=text),
    "PlanTask": fields(
        id=identifier,
        title=text,
        brief=text,
        owner=variants("ChatAnswer", "Investigate", "Human", "Session", Routine=text),
    ),
    "SetScoutFeed": fields(feed=nullable(text)),
    "SetReportVerdict": fields(thread=identifier, outcome=nullable(variants("Resolved", "Dismissed")), reason=text),
    "AddReportTask": fields(thread=identifier, id=identifier, title=text, instructions=text),
    "AddConfiguredTask": fields(
        start=default(flag, True),
        id=identifier,
        title=text,
        model=nullable(text, omit=True),
        reasoning_effort=nullable(text, omit=True),
        instructions=nullable(text, omit=True),
        billing=nullable(text, omit=True),
        untitled=default(flag, False),
    ),
    "AcceptTaskSuggestion": fields(parent=identifier, id=identifier, title=text),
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
    "AllowReviewedAction": fields(task=identifier, expected_review=unsigned, action_kind=text, rule_id=identifier),
    "CancelRun": fields(task=identifier),
    "MoveTask": fields(task=identifier, column=variants("Todo", "InProgress", "NeedsYou", "Done")),
    "StartTask": fields(task=identifier),
    "StartTaskWithInput": fields(task=identifier, message=text, model=nullable(text)),
    "SetMission": fields(mission=text),
    "AddGoal": fields(goal=fields(id=identifier, text=text, progress=progress)),
    "UpdateGoalProgress": fields(goal=identifier, progress=progress),
    "AddRule": fields(rule=rule),
    "RemoveRule": fields(rule=identifier),
    "SetWatch": fields(watches=watches),
    "SetTopicWatches": fields(watches=watches),
    "SetContextSources": fields(sources=watches),
    "AddContextSource": fields(source=watch, by_agent=default(flag, False)),
    "SelectGithubRepository": fields(previous=nullable(identifier), id=identifier, repository=text),
    "RemoveContextSource": fields(source=identifier),
    "SetRoutineWatches": fields(routine=text, watches=watches),
    "ReceiveReport": fields(
        thread=identifier, message=identifier, report_id=text, title=text, summary=text, url=text, at=timestamp
    ),
    "MarkSeen": fields(thread=identifier),
    "AddFact": fields(fact=fact),
    "SupersedeFact": fields(old=identifier, new=fact),
    "RemoveFact": fields(fact=identifier),
    "Chat": fields(message_id=identifier, text=text, task_id=identifier, queue=default(flag, False)),
    "Reply": fields(thread=identifier, text=text),
    "Reconnect": fields(connection=text),
    "SetTopicSetting": fields(key=text, enabled=flag),
    "ReleaseSource": fields(key=identifier),
    "StartRoutine": fields(routine=text, variables=mapping),
    "AcknowledgeRoutineDispatch": fields(routine=text, expected=identifier),
    "SetRoutine": fields(
        routine=fields(watches=default(watches, []), id=text, name=text, trigger=text, backend=text, external_id=text)
    ),
}


def command(value: Any) -> dict:
    data = mapping(value)
    if "kind" not in data:
        raise ValidationError("missing field `kind`")
    kind = text(data["kind"])
    if kind not in COMMANDS:
        raise ValidationError(f"Unknown topic command: {kind}")
    return {"kind": kind, **COMMANDS[kind](data)}


envelope = fields(id=identifier, topic=identifier, issued_at=timestamp, command=command)
