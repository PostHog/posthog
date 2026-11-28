"""Editing a message the user sent: where a successor run cuts its history, and what it sends again.

A run log is append-only, so an edit never rewrites one. The run that an edit creates stores the address of
the edited message as its cut. A history read keeps the log of the run at that address only before the
address, and drops the runs between that run and the cut.
"""

import re
import json
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from posthog.dataclasses import frozen

from products.posthog_ai.backend.turn_suggestions.transcript import human_text, is_turn_text
from products.tasks.backend.constants import EDIT_CUT_STATE_KEY

if TYPE_CHECKING:
    from products.tasks.backend.models import TaskRun


@frozen
class LogCut:
    """The address of an edited message: its run, and its index in that run's own log."""

    run_id: str
    index: int

    def to_state(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "index": self.index}


@frozen
class HistorySegment:
    """One run of a history read. ``end`` is the number of its log entries the read keeps, or ``None`` for all."""

    run: "TaskRun"
    end: int | None = None


@frozen
class AttachedArtifact:
    """A file a user message carried: the run whose manifest lists it, and its id there."""

    run_id: str
    artifact_id: str


@frozen
class EditedMessage:
    """The user message at an address: its visible text, the context blocks sent before that text, the
    permission mode the run was in when the user sent it, and the files it carried."""

    text: str
    context: str
    mode: str | None
    artifacts: tuple[AttachedArtifact, ...] = ()


def log_cut_from_state(state: Mapping[str, Any] | None) -> LogCut | None:
    cut = (state or {}).get(EDIT_CUT_STATE_KEY)
    if not isinstance(cut, Mapping):
        return None
    run_id, index = cut.get("run_id"), cut.get("index")
    if not isinstance(run_id, str) or not run_id or isinstance(index, bool) or not isinstance(index, int):
        return None
    if index < 0:
        return None
    return LogCut(run_id=run_id, index=index)


def history_segments(chain: Sequence["TaskRun"]) -> list[HistorySegment]:
    """The runs of a history chain, oldest first, with each edit cut applied.

    A run with a cut drops every run before it back to the run at the cut, and that run keeps only the entries
    before the cut. A cut whose run is not in the chain drops every run before it.
    """
    segments: list[HistorySegment] = []
    cut: LogCut | None = None
    for run in reversed(chain):
        end: int | None = None
        if cut is not None:
            if str(run.id) != cut.run_id:
                continue
            end = cut.index
        segments.append(HistorySegment(run=run, end=end))
        cut = log_cut_from_state(run.state)
    segments.reverse()
    return segments


def _notification(line: str) -> dict[str, Any]:
    try:
        entry = json.loads(line)
    except ValueError:
        return {}
    notification = entry.get("notification") if isinstance(entry, dict) else None
    return notification if isinstance(notification, dict) else {}


def _params(notification: Mapping[str, Any]) -> dict[str, Any]:
    params = notification.get("params")
    return params if isinstance(params, dict) else {}


def _session_update(notification: Mapping[str, Any]) -> dict[str, Any]:
    update = _params(notification).get("update")
    return update if isinstance(update, dict) else {}


def _is_hidden(block: object) -> bool:
    meta = block.get("_meta") if isinstance(block, dict) else None
    ui = meta.get("ui") if isinstance(meta, dict) else None
    return isinstance(ui, dict) and ui.get("hidden") is True


def _sent_text(notification: Mapping[str, Any]) -> str:
    """The text of a user message as it was sent, with its context blocks."""
    if notification.get("method") == "session/update":
        update = _session_update(notification)
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else update.get("text")
        return text if isinstance(text, str) else ""
    content = _params(notification).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str) and not _is_hidden(block)
        )
    return ""


def _mode_update(notification: Mapping[str, Any]) -> str | None:
    if notification.get("method") != "session/update":
        return None
    update = _session_update(notification)
    if update.get("sessionUpdate") != "current_mode_update":
        return None
    mode = update.get("currentModeId") or update.get("mode")
    return mode if isinstance(mode, str) and mode else None


def _is_user_entry(notification: Mapping[str, Any]) -> bool:
    method = notification.get("method")
    if method == "_posthog/user_message":
        return True
    return method == "session/update" and _session_update(notification).get("sessionUpdate") in (
        "user_message",
        "user_message_chunk",
    )


# The same rule as `startsWithAgentCommand` in the PostHog AI frontend: a command name, then a space or the end.
_AGENT_COMMAND = re.compile(r"^/[A-Za-z][\w:.-]*(\s|$)")


def is_agent_command(text: str) -> bool:
    """Whether a message is an agent slash command such as `/compact`. App commands never reach a run log."""
    return _AGENT_COMMAND.match(text.strip()) is not None


def cleared_after(segment_entries: Sequence[Sequence[str]], index: int) -> bool:
    """Whether a `/clear` boundary follows the entry at ``index`` of the first segment's entries.

    ``segment_entries`` holds the log entries a history read keeps, for the message's run and each run after it.
    A resume keeps only the turns after the last boundary, so a message before one is not in the agent's context.
    """
    for position, entries in enumerate(segment_entries):
        for line in entries[index + 1 :] if position == 0 else entries:
            if "conversation_cleared" in line and _notification(line).get("method") == "_posthog/conversation_cleared":
                return True
    return False


_MESSAGE_BREAKS = frozenset({"tool_call", "agent_thought_chunk"})
_MARKER_METHODS = frozenset({"_posthog/compact_boundary", "_posthog/conversation_cleared"})


# The PostHog MCP server under any of the names a harness gives it, as `isPostHogExecTool` in the frontend reads it.
_POSTHOG_MCP_TOOL = re.compile(r"^mcp__(?:plugin_)?posthog(?:_[^_]+)*__(?P<tool>.+)$")
# The `exec` verbs that only read the tool catalogue. `call` runs a tool; anything else is refused by the server.
_EXEC_CATALOG_VERBS = frozenset({"tools", "search", "info", "schema", "help", "learn"})
# The flags the server strips before the tool name of a `call`, as `parseCallFlags` in services/mcp reads them.
_EXEC_CALL_FLAGS = frozenset({"--json", "--confirm", "--no-skills"})
_UNREADABLE_EXEC_COMMAND = "<unreadable exec command>"


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tool_call_name(update: Mapping[str, Any]) -> str | None:
    meta = _dict(update.get("_meta"))
    claude = _dict(meta.get("claudeCode"))
    posthog = _dict(meta.get("posthog"))
    mcp = _dict(posthog.get("mcp"))
    if isinstance(mcp.get("server"), str) and isinstance(mcp.get("tool"), str):
        return f"mcp__{mcp['server']}__{mcp['tool']}"
    for name in (claude.get("toolName"), posthog.get("toolName")):
        if isinstance(name, str) and name:
            return name
    return None


def _posthog_tool_called(name: str, command: object) -> str | None:
    """The PostHog tool a call ran, ``""`` for a catalogue lookup, or ``None`` for a call to another tool.

    A harness that runs PostHog tools through the single ``exec`` tool names the inner tool only in the command, such
    as ``call --json dashboard-create {...}``.
    """
    match = _POSTHOG_MCP_TOOL.match(name)
    if match is None:
        return None
    if match.group("tool") != "exec":
        return match.group("tool")
    words = command.split() if isinstance(command, str) else []
    verb = words[0].lower() if words else ""
    if verb in _EXEC_CATALOG_VERBS:
        return ""
    tool = next((word for word in words[1:] if word not in _EXEC_CALL_FLAGS), None) if verb == "call" else None
    # A command whose tool can't be read names no catalogued tool, so it counts as a change.
    return tool or _UNREADABLE_EXEC_COMMAND


def removed_turns_change_project(
    segment_entries: Sequence[Sequence[str]], index: int, read_only_tools: Collection[str]
) -> bool:
    """Whether the turns an edit at ``index`` of the first segment removes changed the user's PostHog project.

    ``segment_entries`` is what ``removed_message_count`` reads. A successful PostHog tool call counts unless the MCP
    tool catalogue marks the tool read-only, so a tool the catalogue doesn't hold counts too. Failed calls and
    catalogue lookups don't count.
    """
    calls: dict[str, dict[str, Any]] = {}
    for position, entries in enumerate(segment_entries):
        for line in entries[index + 1 :] if position == 0 else entries:
            if "tool_call" not in line:
                continue
            update = _session_update(_notification(line))
            call_id = update.get("toolCallId")
            if update.get("sessionUpdate") not in ("tool_call", "tool_call_update") or not isinstance(call_id, str):
                continue
            call = calls.setdefault(call_id, {})
            if (name := _tool_call_name(update)) is not None:
                call["name"] = name
            raw_input = update.get("rawInput")
            if isinstance(raw_input, dict) and isinstance(raw_input.get("command"), str):
                call["command"] = raw_input["command"]
            if isinstance(update.get("status"), str):
                call["status"] = update["status"]
    for call in calls.values():
        if call.get("status") != "completed" or not isinstance(call.get("name"), str):
            continue
        tool = _posthog_tool_called(call["name"], call.get("command"))
        if tool and tool not in read_only_tools:
            return True
    return False


def removed_message_count(segment_entries: Sequence[Sequence[str]], index: int) -> int:
    """How many user and assistant messages an edit at ``index`` of the first segment removes.

    ``segment_entries`` holds the entries a history read keeps, for the message's run and each run after it. Only
    the bubbles a person sees count: a user message once, however many echoes repeat it, and an assistant message
    once per stretch of text between tool calls, thinking and markers. The edited message itself is replaced, not
    removed, so it does not count.
    """
    user, agent = _messages_after(segment_entries, index)
    return user + agent


def position_from_end(segment_entries: Sequence[Sequence[str]], index: int) -> int:
    """The edited message's place among the user's messages, counted from the end of the conversation: 1 is the
    last one. The same rule as `positionFromEnd` in the PostHog AI frontend."""
    user, _ = _messages_after(segment_entries, index)
    return user + 1


def _messages_after(segment_entries: Sequence[Sequence[str]], index: int) -> tuple[int, int]:
    user = 0
    agent = 0
    # The entries right after the edited message are its own echoes, so they start as part of a user message.
    previous = "user"
    for position, entries in enumerate(segment_entries):
        for line in entries[index + 1 :] if position == 0 else entries:
            notification = _notification(line)
            method = notification.get("method")
            if _is_user_entry(notification):
                human = human_text(method if isinstance(method, str) else None, _params(notification))
                if previous != "user" and human is not None and is_turn_text(human.text):
                    user += 1
                previous = "user"
                continue
            if method in _MARKER_METHODS:
                previous = "marker"
                continue
            if method != "session/update":
                continue
            kind = _session_update(notification).get("sessionUpdate")
            if kind in ("agent_message_chunk", "agent_message"):
                if previous != "agent":
                    agent += 1
                previous = "agent"
            elif kind in _MESSAGE_BREAKS:
                previous = "tool"
    return user, agent


def turn_is_complete(entries: Sequence[str]) -> bool:
    """Whether the agent finished the last turn in one run's log entries: a turn completion came after the
    last user message. A log with no completion yet, such as a run still booting, has no finished turn."""
    complete = False
    for line in entries:
        if "turn_complete" not in line and "user_message" not in line:
            continue
        notification = _notification(line)
        if notification.get("method") == "_posthog/turn_complete":
            complete = True
        elif _is_user_entry(notification):
            complete = False
    return complete


def _content_blocks(notification: Mapping[str, Any]) -> list[object]:
    if notification.get("method") == "session/update":
        content = _session_update(notification).get("content")
    else:
        content = _params(notification).get("content")
    if isinstance(content, list):
        return content
    return [content] if isinstance(content, dict) else []


def _artifact_from_uri(uri: str) -> AttachedArtifact | None:
    """The run and artifact a sandbox attachment path names: `.posthog/attachments/<run_id>/<artifact_id>/<name>`."""
    segments = [segment for segment in (urlparse(uri).path or uri).split("/") if segment]
    marker = len(segments) - 1 - segments[::-1].index("attachments") if "attachments" in segments else -1
    if marker < 1 or segments[marker - 1] != ".posthog" or len(segments) < marker + 4:
        return None
    return AttachedArtifact(run_id=segments[marker + 1], artifact_id=segments[marker + 2])


def _attached_artifacts(entries: Sequence[str]) -> tuple[AttachedArtifact, ...]:
    """The files of the user message whose entries open ``entries``. Its echo repeats the blocks, so each artifact
    counts once."""
    artifacts: dict[str, AttachedArtifact] = {}
    for line in entries:
        notification = _notification(line)
        if not _is_user_entry(notification):
            break
        for block in _content_blocks(notification):
            if not isinstance(block, dict) or block.get("type") not in ("resource_link", "image"):
                continue
            uri = block.get("uri")
            artifact = _artifact_from_uri(uri) if isinstance(uri, str) else None
            if artifact is not None:
                artifacts.setdefault(artifact.artifact_id, artifact)
    return tuple(artifacts.values())


def edited_message_at(entries: Sequence[str], index: int) -> EditedMessage | None:
    """The user message that opens a turn at ``index`` of one run's log entries, or ``None`` when the entry
    there is anything else."""
    if index < 0 or index >= len(entries) or "user_message" not in entries[index]:
        return None
    notification = _notification(entries[index])
    method = notification.get("method")
    human = human_text(method if isinstance(method, str) else None, _params(notification))
    if human is None or not is_turn_text(human.text):
        return None
    sent = _sent_text(notification).rstrip()
    context = sent[: len(sent) - len(human.text)].rstrip() if sent.endswith(human.text) else ""
    mode: str | None = None
    for line in entries[:index]:
        if "current_mode_update" in line and (update := _mode_update(_notification(line))) is not None:
            mode = update
    return EditedMessage(text=human.text, context=context, mode=mode, artifacts=_attached_artifacts(entries[index:]))


def _prompt_text(notification: Mapping[str, Any]) -> str:
    prompt = _params(notification).get("prompt")
    if not isinstance(prompt, list):
        return ""
    return "".join(
        block["text"]
        for block in prompt
        if isinstance(block, dict) and isinstance(block.get("text"), str) and not _is_hidden(block)
    )


def message_start(entries: Sequence[str], index: int) -> int:
    """Where an edit at ``index`` of one run's log entries cuts: at the `session/prompt` request that sent the user
    message to the agent, when one comes after the previous turn, else at ``index``.

    The request carries the message text, so a cut at the message itself would keep that text in the history.
    """
    message = edited_message_at(entries, index)
    if message is None:
        return index
    for position in range(index - 1, -1, -1):
        notification = _notification(entries[position])
        method = notification.get("method")
        if method == "session/prompt":
            return position if _prompt_text(notification).rstrip().endswith(message.text) else index
        if (
            _is_user_entry(notification)
            or method == "_posthog/turn_complete"
            or _session_update(notification).get("sessionUpdate") in ("agent_message", "agent_message_chunk")
        ):
            return index
    return index


def edited_message_content(message: EditedMessage, text: str) -> str:
    """The new message to send in place of ``message``, with the context blocks the original carried."""
    return f"{message.context}\n\n{text}" if message.context else text
