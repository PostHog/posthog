from __future__ import annotations

import re
import json
from collections.abc import Iterable
from typing import Any

from products.tasks.backend.logic.log_slice import TOOL_SESSION_UPDATES, USER_SESSION_UPDATES
from products.tasks.backend.logic.services.custom_prompt_internals import (
    AGENT_ERROR_METHOD,
    PI_END_TURN_STOP_REASON,
    extract_text,
    is_subagent_update,
)

END_TURN = "end_turn"
PI_TOOL_EVENTS = frozenset({"tool_call_started", "tool_call_updated"})
AGENT_MESSAGE_UPDATES = frozenset({"agent_message", "agent_message_chunk"})
WARNING_LEVELS = frozenset({"warn", "warning", "error"})
TOOL_DONE_STATUSES = frozenset({"completed", "failed"})
TOOL_INPUT_KEYS = ("command", "query", "file_path", "path", "pattern", "url", "prompt", "summary")
TEXT_LIMIT = 300
TOOL_INPUT_LIMIT = 160
MCP_FAILURE = re.compile(r"\b(CONNECT_TIMEOUT|ECONNREFUSED|ETIMEDOUT|ENOTFOUND|ECONNRESET)\b(?:\s+after\s+(\d+)\s*ms)?")


def view_of(entries: Iterable[dict[str, Any]], *, final: bool) -> list[dict[str, Any]]:
    view = _View()
    for entry in entries:
        notification = entry.get("notification")
        pi_event = entry.get("event")
        if entry.get("type") == "notification" and isinstance(notification, dict):
            view.add_notification(notification, entry.get("timestamp"))
        elif entry.get("type") == "pi_event" and isinstance(pi_event, dict):
            view.add_pi_event(pi_event)
    if final:
        view.flush_pi_reply()
        for summary in view.tool_summaries.values():
            view.add("tool", summary, None, status="pending")
    return view.items


class _View:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.tool_names: dict[str, str] = {}
        self.tool_summaries: dict[str, str] = {}
        self.tools_done: set[str] = set()
        self.diagnosed: set[str] = set()
        self.pi_reply: list[str] = []
        self.pi_reply_timestamp: object = None

    def add(self, kind: str, text: str, timestamp: object, **extra: Any) -> None:
        self.flush_pi_reply()
        self.items.append({"kind": kind, "text": text, "timestamp": timestamp, **extra})

    def add_pi_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        timestamp = event.get("timestamp")
        if kind == "assistant_message_chunk":
            self.add_pi_chunk(event.get("content"), timestamp)
            return
        self.flush_pi_reply()
        if kind == "user_message":
            content = event.get("content")
            blocks = content if isinstance(content, list) else []
            text = " ".join(extract_text({"content": block}) or "" for block in blocks)
            if text.strip():
                self.add("user", _clip(text, TEXT_LIMIT), timestamp)
        elif kind in PI_TOOL_EVENTS and isinstance(event.get("toolCall"), dict):
            tool_call = event["toolCall"]
            self.add_tool_update({**tool_call, "toolCallId": tool_call.get("id")}, timestamp)
        elif kind == "turn_completed":
            stop_reason = event.get("stopReason")
            self.add_stop(
                {"stopReason": END_TURN if stop_reason in (None, PI_END_TURN_STOP_REASON) else stop_reason}, timestamp
            )
        elif kind == "runtime_error" and isinstance(event.get("message"), str):
            self.add("error", _clip(event["message"], TEXT_LIMIT), timestamp)
        elif kind == "progress":
            self.add_progress(event, timestamp)

    def add_pi_chunk(self, content: object, timestamp: object) -> None:
        text = content.get("text") if isinstance(content, dict) else None
        if not isinstance(text, str) or not text:
            return
        if not self.pi_reply:
            self.pi_reply_timestamp = timestamp
        self.pi_reply.append(text)

    def flush_pi_reply(self) -> None:
        text = "".join(self.pi_reply).strip()
        self.pi_reply = []
        if text:
            self.add("agent", text, self.pi_reply_timestamp)
            self.diagnose(text, self.pi_reply_timestamp)

    def add_notification(self, notification: dict[str, Any], timestamp: object) -> None:
        method = notification.get("method")
        params = notification.get("params")
        params = params if isinstance(params, dict) else {}
        result = notification.get("result")
        if isinstance(result, dict) and isinstance(result.get("stopReason"), str):
            self.add_stop(result, timestamp)
        elif method == "session/update":
            self.add_update(params.get("update"), timestamp)
        elif method == "_posthog/progress":
            self.add_progress(params, timestamp)
        elif method == AGENT_ERROR_METHOD:
            self.add_agent_error(params, timestamp)
        elif method == "_posthog/console":
            self.add_console(params, timestamp)

    def add_stop(self, result: dict[str, Any], timestamp: object) -> None:
        stop_reason = result["stopReason"]
        if stop_reason == END_TURN:
            self.add("turn", "turn ended", timestamp, stop_reason=stop_reason)
            return
        meta = result.get("_meta")
        interrupt = meta.get("interruptReason") if isinstance(meta, dict) else None
        detail = f"{stop_reason} ({interrupt})" if isinstance(interrupt, str) else stop_reason
        self.add("error", f"turn stopped: {detail}", timestamp, stop_reason=stop_reason)

    def add_update(self, update: object, timestamp: object) -> None:
        if not isinstance(update, dict) or is_subagent_update(update):
            return
        kind = update.get("sessionUpdate")
        if kind in TOOL_SESSION_UPDATES:
            self.add_tool_update(update, timestamp)
            return
        text = extract_text(update)
        if not text:
            return
        if kind in AGENT_MESSAGE_UPDATES:
            self.add("agent", text, timestamp)
            self.diagnose(text, timestamp)
        elif kind in USER_SESSION_UPDATES:
            self.add("user", _clip(text, TEXT_LIMIT), timestamp)

    def add_tool_update(self, update: dict[str, Any], timestamp: object) -> None:
        tool_call_id = update.get("toolCallId")
        if not isinstance(tool_call_id, str) or tool_call_id in self.tools_done:
            return
        name = self.tool_names.setdefault(tool_call_id, _tool_name(update))
        raw_input = update.get("rawInput")
        if isinstance(raw_input, dict) and raw_input:
            self.tool_summaries[tool_call_id] = f"{name} {_tool_input(raw_input)}"
        else:
            self.tool_summaries.setdefault(tool_call_id, name)
        status = update.get("status")
        if status not in TOOL_DONE_STATUSES:
            return
        summary = self.tool_summaries.pop(tool_call_id)
        self.tools_done.add(tool_call_id)
        raw_output = update.get("rawOutput")
        if status == "failed" or (isinstance(raw_output, dict) and raw_output.get("isError") is True):
            self.add("tool", summary, timestamp, status="failed", detail=_tool_error(update))
        else:
            self.add("tool", summary, timestamp, status="completed")

    def add_progress(self, params: dict[str, Any], timestamp: object) -> None:
        label = params.get("label")
        if not isinstance(label, str):
            return
        if params.get("status") in ("failed", "cancelled"):
            self.add("error", f"{label} ({params['status']})", timestamp)
        else:
            self.add("progress", label, timestamp)

    def add_agent_error(self, params: dict[str, Any], timestamp: object) -> None:
        message = params.get("message")
        if not isinstance(message, str) or not message.strip():
            return
        category = params.get("errorCategory") or params.get("error_category")
        prefix = f"{category}: " if isinstance(category, str) and category else ""
        self.add("error", f"{prefix}{message.strip()}", timestamp)

    def add_console(self, params: dict[str, Any], timestamp: object) -> None:
        message = params.get("message")
        if not isinstance(message, str) or not message.strip():
            return
        if params.get("level") in WARNING_LEVELS:
            self.add("warning", _clip(message.strip().splitlines()[0], TEXT_LIMIT), timestamp)
        self.diagnose(message, timestamp)

    def diagnose(self, text: str, timestamp: object) -> None:
        for line in text.splitlines():
            match = MCP_FAILURE.search(line) if "mcp" in line.lower() else None
            if match is None or match.group(1) in self.diagnosed:
                continue
            code, after_ms = match.groups()
            self.diagnosed.add(code)
            detail = f"{code} after {after_ms}ms" if after_ms else code
            self.add("error", f"MCP server didn't connect ({detail})", timestamp)


def _tool_name(update: dict[str, Any]) -> str:
    meta = update.get("_meta")
    claude = meta.get("claudeCode") if isinstance(meta, dict) else None
    name = claude.get("toolName") if isinstance(claude, dict) else None
    if not isinstance(name, str):
        title = update.get("title")
        name = title if isinstance(title, str) else "tool"
    if name.startswith("mcp__"):
        return name.removeprefix("mcp__").replace("__", ".")
    return name


def _tool_input(raw_input: dict[str, Any]) -> str:
    for key in TOOL_INPUT_KEYS:
        value = raw_input.get(key)
        if isinstance(value, str) and value:
            return _clip(value, TOOL_INPUT_LIMIT)
    return _clip(json.dumps(raw_input, separators=(",", ":"), ensure_ascii=False), TOOL_INPUT_LIMIT)


def _tool_error(update: dict[str, Any]) -> str | None:
    content = update.get("content")
    for block in content if isinstance(content, list) else []:
        inner = block.get("content") if isinstance(block, dict) else None
        text = inner.get("text") if isinstance(inner, dict) else None
        if isinstance(text, str) and text.strip():
            return _clip(text, TEXT_LIMIT)
    return None


def _clip(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"
