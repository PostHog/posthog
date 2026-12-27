"""Running a scan and mapping the mission's answer onto the session's clock and citations."""

import re
from collections.abc import Sequence
from typing import TypeVar
from uuid import uuid4

from google.genai import types
from pydantic import BaseModel

from products.replay_vision.backend.core.scanners.base import (
    TIMESTAMP_CITATION_RE,
    BaseScanner,
    ChipSegment,
    Segment,
    SignalFinding,
    TextSegment,
)
from products.replay_vision.backend.temporal.navigation import navigation_timeline
from products.replay_vision.backend.temporal.network_capture import SessionNetworkPayload
from products.replay_vision.backend.temporal.network_tool import build_network_index
from products.replay_vision.backend.temporal.pii_check import keep_unrequested_pii_out
from products.replay_vision.backend.temporal.types import (
    ScannerCallOutput,
    ScannerLlmInputs,
    ScannerSnapshot,
    SessionIdentity,
)
from products.replay_vision.backend.temporal.video_clock import VideoClock
from products.session_replay.backend.facade.contracts import NavigationChange

from . import mission

_OutputT = TypeVar("_OutputT", bound=BaseModel)


def _signal_on_session_clock(signal: SignalFinding, clock: VideoClock) -> SignalFinding:
    """Signal bounds come back in video seconds; downstream absolute-time math needs session seconds."""
    return signal.model_copy(
        update={
            "start_time": clock.video_s_to_session_s(signal.start_time),
            "end_time": clock.video_s_to_session_s(signal.end_time),
        }
    )


async def run_scan(
    *,
    snapshot: ScannerSnapshot,
    scanner: BaseScanner,
    llm_inputs: ScannerLlmInputs,
    team_name: str,
    file_uri: str,
    mime_type: str,
    team_id: int,
    video_clock: VideoClock,
    navigation: Sequence[NavigationChange] = (),
    network_payload: SessionNetworkPayload | None = None,
    trace_id: str | None = None,
) -> ScannerCallOutput:
    """Run the scanner conversation over an already-uploaded video, independent of where the inputs came from.

    `scanner` is required (no snapshot fallback) so no caller can
    silently skip the known-freeform-tags injection. The production activity checks AI data-processing consent
    before calling this; any other caller must do the same before recording data reaches the provider.
    """
    # Built before the preamble so one object decides both the wording and what a network lookup returns, which
    # keeps the prompt from promising network data the scan does not carry.
    network_index = build_network_index(network_payload, llm_inputs.metadata.start_time, video_clock)
    navigation_entries, navigation_dropped = navigation_timeline(navigation)
    duration_ms = int(llm_inputs.metadata.duration_seconds * 1000)
    scanner = scanner.bind_session(video_clock, duration_ms)

    preamble_text = scanner.preamble(
        team_name=team_name,
        session_metadata=llm_inputs.metadata.as_prompt_dict(),
        touch=llm_inputs.metadata.touch,
        session_identity=llm_inputs.identity.as_prompt_dict(),
        navigation=[entry.model_dump() for entry in navigation_entries],
        navigation_dropped=navigation_dropped,
        events_truncated=llm_inputs.events_truncated,
        product_context=llm_inputs.product_context,
        event_descriptions=llm_inputs.event_descriptions,
        network_state=network_index.state(),
    )
    video_part = types.Part(file_data=types.FileData(file_uri=file_uri, mime_type=mime_type))

    outcome = await mission._run_mission(
        scanner=scanner,
        snapshot=snapshot,
        video_part=video_part,
        preamble_text=preamble_text,
        team_id=team_id,
        llm_inputs=llm_inputs,
        video_clock=video_clock,
        network_index=network_index,
        trace_id=trace_id if trace_id is not None else str(uuid4()),
    )
    # Before citations resolve, so a rewrite keeps the `(t N)` markers the segment parser reads.
    checked = await keep_unrequested_pii_out(
        outcome.finalized,
        team_id=team_id,
        question=getattr(scanner, "prompt", "") or "",
        identity_values=_identity_values(llm_inputs.identity),
        scanner_type=snapshot.scanner_type.value,
        trace_id=trace_id if trace_id is not None else str(uuid4()),
    )
    finalized = _resolve_citations(checked, scanner, duration_ms, video_clock)
    finalized = finalized.model_copy(
        update={"key_moment_ms": _key_moment_session_ms(outcome.key_moment_video_s, duration_ms, video_clock)}
    )
    finalized = scanner.resolve_session_clock(finalized, outcome.core_response, video_clock, duration_ms)
    signals = [_signal_on_session_clock(signal, video_clock) for signal in outcome.signals]
    return ScannerCallOutput(
        model_output=finalized,
        signals=signals,
        thumbnail_video_s=outcome.thumbnail_video_s,
        # Read off `outcome.signals`, which is still on the video clock; `signals` above is not.
        signal_video_spans=[(s.start_time, s.end_time) for s in outcome.signals],
    )


def _identity_values(identity: SessionIdentity) -> list[str]:
    """The values `<session_identity>` lets a scanner name when its question asks who the session belongs to."""
    values = [identity.person_email, identity.person_name, identity.person_organization]
    return [value for value in [*values, *(group.name for group in identity.groups)] if value]


def _resolve_citations(
    finalized: _OutputT,
    scanner: BaseScanner,
    duration_ms: int,
    clock: VideoClock,
) -> _OutputT:
    """Walk each `(t <sec>)` marker in the citation fields: drop out-of-range ones, build the plain text, and persist a parallel render-ready segment list."""
    field_updates: dict[str, str | list[Segment]] = {}
    for field in scanner.citation_fields:
        text = getattr(finalized, field, None)
        if not isinstance(text, str):
            continue
        plain, segments = _extract_segments(text, duration_ms, clock)
        field_updates[field] = plain
        field_updates[f"{field}_segments"] = segments

    if field_updates:
        finalized = finalized.model_copy(update=field_updates)
    return finalized


def _key_moment_session_ms(video_s: int | None, duration_ms: int, clock: VideoClock) -> int | None:
    """Move the model's key moment onto the session clock, or None when it skipped the pick or named a time past
    the video. Same bound as a citation, because the clock would clamp an invented time onto the recording's end."""
    if video_s is None:
        return None
    longest_citable_s = duration_ms / 1000 if clock.is_identity else clock.video_duration_s
    if longest_citable_s is not None and video_s > longest_citable_s:
        return None
    return min(clock.video_s_to_session_ms(video_s), duration_ms)


def _extract_segments(text: str, duration_ms: int, clock: VideoClock) -> tuple[str, list[Segment]]:
    """Walk `(t <sec>)` markers in `text`; drop times past the recording; return (plain text, render-ready text/chip segments).

    The model cites video seconds, which is the scale it can index exactly. `clock` converts each one to the
    session milliseconds the player seeks to, so a citation survives the stretches the rasterizer cut.
    """
    plain_parts: list[str] = []
    segments: list[Segment] = []
    last_end = 0
    for match in TIMESTAMP_CITATION_RE.finditer(text):
        chunk = text[last_end : match.start()]
        plain_parts.append(chunk)
        if chunk:
            segments.append(TextSegment(value=chunk))
        # A leaked comma-joined marker like `(t 12, 34)` carries several moments, one chip each.
        for raw_seconds in re.findall(r"\d+", match.group(1)):
            video_s = float(raw_seconds)
            # Drop citations past the video's end (a time the model invented) before converting, because the
            # clock clamps past its last span and would turn any such value into the recording endpoint. No
            # slack: a moment the model can see has a video second inside the video. The marker is stripped either way.
            longest_citable_s = clock.citable_duration_s(duration_ms / 1000)
            if longest_citable_s is not None and video_s <= longest_citable_s:
                segments.append(ChipSegment(timestamp_ms=clock.video_s_to_session_ms(video_s)))
        last_end = match.end()
    trailing = text[last_end:]
    plain_parts.append(trailing)
    if trailing:
        segments.append(TextSegment(value=trailing))
    return "".join(plain_parts), segments
