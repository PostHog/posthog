"""Shared fixtures for multi-turn session log tests.

The sandbox agent writes one JSON object per line to S3. The multi-turn runner
parses those lines to track turn completion. These helpers build the minimum
shape that _check_logs recognizes.
"""

import json
from dataclasses import dataclass

from products.tasks.backend.storage import TaskRunLog


def _agent_message_line(text: str) -> str:
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message",
                        "content": {"type": "text", "text": text},
                    }
                },
            }
        }
    )


def _tool_call_line(name: str = "grep") -> str:
    # A tool call is activity that does NOT change the trailing agent_message, so it can land
    # between an observed message and a null-cost usage_update without altering last_message.
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "tool_call", "title": name}},
            }
        }
    )


def _structured_output_line(raw_input: dict) -> str:
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "_meta": {"claudeCode": {"toolName": "StructuredOutput"}},
                        "toolCallId": "toolu_structured",
                        "rawInput": raw_input,
                        "title": "StructuredOutput",
                    }
                },
            }
        }
    )


def _agent_message_chunk_line(text: str) -> str:
    # The agent sometimes streams its response as consecutive agent_message_chunk slices;
    # _check_logs concatenates them when reconstructing the turn's final message.
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": text},
                    }
                },
            }
        }
    )


def _end_turn_line() -> str:
    return json.dumps({"notification": {"result": {"stopReason": "end_turn"}}})


def _pi_event_line(event: dict) -> str:
    return json.dumps({"type": "pi_event", "event": event})


def _pi_text_line(text: str, timestamp: int = 1) -> str:
    return _pi_event_line(
        {"type": "assistant_message_chunk", "timestamp": timestamp, "content": {"type": "text", "text": text}}
    )


def _pi_compaction_lines(summary: str | None, timestamp: int = 5) -> list[str]:
    lines = [
        _pi_event_line({"type": "runtime_status", "timestamp": timestamp - 1, "status": "compacting"}),
        _pi_event_line({"type": "runtime_status", "timestamp": timestamp, "status": "compacting", "isComplete": True}),
    ]
    return [*lines, _pi_text_line(summary, timestamp=timestamp)] if summary else lines


def _pi_turn_completed_line(stop_reason: str = "stop") -> str:
    return _pi_event_line({"type": "turn_completed", "stopReason": stop_reason})


def _refusal_line(error_category: str | None = None) -> str:
    meta = {"_meta": {"errorCategory": error_category}} if error_category else {}
    return json.dumps({"notification": {"result": {"stopReason": "refusal", **meta}}})


def _user_message_line(text: str) -> str:
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "user_message",
                        "content": {"type": "text", "text": text},
                    }
                },
            }
        }
    )


def _agent_error_line(message: str, category: str | None = None) -> str:
    """Build a `_posthog/error` notification line as the sandbox agent emits on a
    terminal failure — the full param set the agent server writes. `category` mirrors
    classifyAgentError() output and is absent on older agent builds."""
    params: dict = {"source": "agent_server", "stopReason": "error", "message": message, "error": message}
    if category is not None:
        params["errorCategory"] = category
    return json.dumps({"notification": {"method": "_posthog/error", "params": params}})


def _usage_update_line(used: int = 1000, cost: float | None = None) -> str:
    # cost is null until the turn finalizes; an explicit null-cost tail with no end_turn is
    # the dropped-finalization fingerprint poll_for_turn salvages on.
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "usage_update",
                        "used": used,
                        "cost": cost,
                    }
                },
            }
        }
    )


def _console_line(message: str = "agentsh network events", method: str = "_posthog/console") -> str:
    # An observability side-channel the relay interleaves into the turn log (agentsh network audit,
    # sandbox credential refresh, stdout). It carries no turn-state and can land AFTER the agent's
    # closing usage_update — the dropped-finalization tail check must skip it, not stop on it.
    return json.dumps({"notification": {"method": method, "params": {"level": "debug", "message": message}}})


def _progress_line(status: str = "failed", step: str = "agent", label: str = "Running agent") -> str:
    # A `_posthog/progress` notification. The workflow's failure/cancel handlers emit one with
    # status="failed" BEFORE the TaskRun reaches its terminal status — that line must stay decisive
    # in the dropped-finalization tail check, not be skipped as informational setup progress.
    return json.dumps(
        {
            "notification": {
                "method": "_posthog/progress",
                "params": {"step": step, "status": status, "label": label, "group": "setup"},
            }
        }
    )


def _cost_less_usage_update_line(used: int = 1000) -> str:
    # Older sandbox builds omit cost entirely — must NOT read as the null-cost fingerprint.
    return json.dumps(
        {
            "notification": {
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "usage_update", "used": used}},
            }
        }
    )


@dataclass(frozen=False)
class FakeTaskRun:
    id: str = "run-1"
    task_id: str = "task-1"
    log_url: str = "s3://fake/log"
    status: str = "running"
    error_message: str | None = None
    state: dict[str, object] | None = None
    finish_report: str | None = None

    @property
    def log(self) -> TaskRunLog:
        return TaskRunLog(key=self.log_url)
