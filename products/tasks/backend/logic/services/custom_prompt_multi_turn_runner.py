from __future__ import annotations

import json
import time
import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import UUID

from pydantic import BaseModel, JsonValue, ValidationError

from products.tasks.backend.facade.api import record_run_failure_cause
from products.tasks.backend.facade.contracts import SessionFile
from products.tasks.backend.facade.profiles import TaskProfile, TaskSource
from products.tasks.backend.models import Task, TaskRun

if TYPE_CHECKING:
    from temporalio.client import WorkflowHandle
from posthog.temporal.common.client import async_connect

from products.tasks.backend.logic.services.custom_prompt_internals import (
    AgentTurnRefused,
    CustomPromptSandboxContext,
    EmptyAgentTurnError,
    OutputFn,
    TurnPollTimeout,
    _create_task_and_trigger as create_task_and_trigger,
    extract_json_from_text,
    poll_for_turn,
)
from products.tasks.backend.temporal.process_task.workflow import ProcessTaskWorkflow

logger = logging.getLogger(__name__)

# Nudge appended to a resent prompt when the agent emits an empty end_turn.
# Kept short to avoid meaningfully changing the cached prefix.
_EMPTY_TURN_RETRY_NUDGE = "\n\nPlease respond now with the JSON object matching the schema above."

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def _required_model_keys(model: type[BaseModel]) -> set[str]:
    """Names a `model` instance cannot be built without, so the extractor can spot the answer object.

    A model whose fields all have defaults validates any stray object as an empty answer, so its
    declared names mark the answer instead.
    """
    keys = {field.alias or name: field.is_required() for name, field in model.model_fields.items()}
    return {key for key, required in keys.items() if required} or set(keys)


class AgentOutputValidationError(ValueError):
    def __init__(self, error: ValidationError, model: type[BaseModel]) -> None:
        fields = {field.alias or name for name, field in model.model_fields.items()}
        self.diagnostics = [
            {"type": item["type"], "loc": list(item["loc"][:1]) if item["loc"] and item["loc"][0] in fields else []}
            for item in error.errors(include_input=False, include_context=False, include_url=False)[:20]
        ]
        super().__init__(f"Agent output failed validation for {model.__name__}: {json.dumps(self.diagnostics)}")


def _json_correction_prompt(prompt: str, error: ValueError, output_schema: dict[str, Any] | None = None) -> str:
    if isinstance(error, AgentOutputValidationError):
        prompt += "\n\nCorrect these validation errors in your previous output:\n" + json.dumps(error.diagnostics)
    prompt += (
        "\n\nYour last reply could not be read as the required JSON object. Return only JSON matching the schema above."
    )
    if output_schema is not None:
        prompt += "\n\nReturn only JSON that matches this schema:\n" + json.dumps(output_schema)
    return prompt


def turn_failure_error_type(error: BaseException) -> str | None:
    if isinstance(error, TurnPollTimeout):
        return "poll_timeout"
    if isinstance(error, AgentTurnRefused):
        return error.category
    if isinstance(error, (EmptyAgentTurnError, ValidationError, ValueError)):
        return "output_parse_failed"
    return None


# Mutable: per-turn log offsets (`log_lines_seen`, `printed_lines`) are updated in place.
@dataclass(frozen=False)
class MultiTurnSession:
    task: Task
    task_run: TaskRun
    log_lines_seen: int = 0
    printed_lines: int = 0
    verbose: bool = False
    output_fn: OutputFn = field(default=None)
    last_full_log: str = ""
    """Cumulative session log (S3 JSONL) as of the latest completed turn. Empty until
    the first turn returns. Callers slice per-turn ranges off it via ``log_lines_seen`` —
    ``poll_for_turn`` already reads the full log each turn and discarded it, so retaining
    it costs nothing extra."""
    # Per-turn poll budget. None falls back to `poll_for_turn`'s default (`MAX_POLL_SECONDS`).
    # Set this below the caller's Temporal activity `start_to_close_timeout` so the
    # dropped-finalization salvage can fire before the activity is cancelled.
    max_poll_seconds: int | None = None
    poll_deadline: float | None = None
    _workflow_handle: WorkflowHandle | None = field(default=None, repr=False)
    _last_turn_error_type: str | None = field(default=None, repr=False)

    @classmethod
    async def start(
        cls,
        prompt: str,
        context: CustomPromptSandboxContext,
        model: type[_ModelT],
        *,
        profile: TaskProfile,
        branch: str | None = None,
        step_name: str = "",
        verbose: bool = False,
        output_fn: OutputFn = None,
        source: TaskSource | None = None,
        spend_signal_id: str | None = None,
        ai_stage: str | None = None,
        ai_agent_name: str | None = None,
        on_task_run_created: Callable[[TaskRun], Awaitable[None]] | None = None,
        before_task_dispatch: Callable[[UUID], dict[str, JsonValue] | None] | None = None,
        origin_key: str | None = None,
        max_poll_seconds: int | None = None,
        fallback_from_text: Callable[[str], _ModelT] | None = None,
        json_retry_prompt: str | None = None,
        max_json_retries: int = 1,
        workflow_id_prefix: str | None = None,
        mcp_credential_owner_id: int | None = None,
        mcp_gateway_server_ids: list[str] | None = None,
        mcp_tool_allowlist: list[str] | None = None,
        output_schema: dict[str, Any] | None = None,
        analytics_query_context: list[dict[str, object]] | None = None,
        files: Sequence[SessionFile] = (),
    ) -> tuple[MultiTurnSession, _ModelT]:
        """Start a multi-turn sandbox session and wait for the first structured response.

        `before_task_dispatch` initializes linked rows in the task creation transaction,
        before the workflow can start. `on_task_run_created` runs after dispatch and
        must not establish a permission boundary for the agent's first turn.

        `max_poll_seconds` caps each turn's poll budget — see the field docstring.

        `fallback_from_text`, if given, salvages a turn whose text the agent *did*
        produce but which failed to parse/validate against `model` (empty, prose, or
        malformed JSON). Instead of failing the whole run, the callback builds a
        `model` instance from the raw end-turn text so the caller still gets a result
        to persist. Single-turn callers (e.g. the Signals scout, whose summary is a
        free-text markdown close-out) use this so an unparseable end-turn no longer
        discards the entire run and its scan-position close-out.

        `json_retry_prompt`, if given, is sent up to `max_json_retries` times on the same
        session when the first turn does not parse/validate against `model`. The agent
        keeps its context, so it can restate its answer as JSON without a new sandbox
        run. `fallback_from_text` applies only if the retry turn fails too.
        """
        if max_json_retries < 0:
            raise ValueError("max_json_retries must not be negative")
        session, last_message = await cls.start_raw(
            prompt=prompt,
            context=context,
            profile=profile,
            branch=branch,
            step_name=step_name,
            verbose=verbose,
            output_fn=output_fn,
            source=source,
            spend_signal_id=spend_signal_id,
            ai_stage=ai_stage,
            ai_agent_name=ai_agent_name,
            on_task_run_created=on_task_run_created,
            before_task_dispatch=before_task_dispatch,
            origin_key=origin_key,
            max_poll_seconds=max_poll_seconds,
            workflow_id_prefix=workflow_id_prefix,
            mcp_credential_owner_id=mcp_credential_owner_id,
            mcp_gateway_server_ids=mcp_gateway_server_ids,
            mcp_tool_allowlist=mcp_tool_allowlist,
            output_schema=output_schema,
            analytics_query_context=analytics_query_context,
            files=files,
        )
        # A retry turn that fails to run is not a parse failure, so it must never reach the salvage path.
        salvageable = True
        try:
            for retry_count in range(max_json_retries + 1):
                try:
                    parsed = cls._parse_and_validate(last_message, model, label="initial turn")
                    break
                except ValueError as error:
                    if json_retry_prompt is None or retry_count >= max_json_retries:
                        raise
                    logger.warning(
                        "multi_turn: initial turn did not validate against %s for run=%s, "
                        "asking for corrected JSON (retry %d/%d, %s)",
                        model.__name__,
                        session.task_run.id,
                        retry_count + 1,
                        max_json_retries,
                        type(error).__name__,
                    )
                    salvageable = False
                    last_message = await session.send_followup_raw(
                        _json_correction_prompt(json_retry_prompt, error, output_schema),
                        label="initial turn json retry",
                    )
                    salvageable = True
        except (Exception, asyncio.CancelledError) as e:
            # Salvage path: the agent produced text but it didn't parse/validate. Rather
            # than discarding the whole run, build the model from the raw text so the caller
            # can still persist a (degraded) result. Only for real parse failures — never for
            # a Temporal cancellation (CancelledError), which must propagate and fail the run.
            if (
                fallback_from_text is not None
                and salvageable
                and isinstance(e, ValueError)
                and last_message is not None
                and not isinstance(e, asyncio.CancelledError)
            ):
                logger.warning(
                    "multi_turn: end-turn did not validate against %s for run=%s — salvaging raw text (%s)",
                    model.__name__,
                    session.task_run.id,
                    type(e).__name__,
                )
                try:
                    salvaged = fallback_from_text(last_message)
                except Exception as fallback_error:
                    # A raising fallback (e.g. a stricter model that also rejects the raw text)
                    # must not escape before teardown — the caller never received the session,
                    # so its own finally is unreachable and the run would wedge in IN_PROGRESS.
                    # Fall through to end the run as failed on the original parse error.
                    logger.warning(
                        "multi_turn: fallback_from_text raised for run=%s (%s)",
                        session.task_run.id,
                        type(fallback_error).__name__,
                    )
                else:
                    return session, salvaged
            # `start()` is about to raise so the caller never receives the session to run its
            # own teardown. End it here so a first-turn parse failure (or a Temporal timeout,
            # which raises CancelledError — a BaseException) doesn't leave the run wedged in
            # IN_PROGRESS. Shield so the failure signal still lands if the cancel re-fires.
            await asyncio.shield(session.end(status="failed", error=str(e), error_type=turn_failure_error_type(e)))
            raise
        return session, parsed

    @classmethod
    async def start_raw(
        cls,
        prompt: str,
        context: CustomPromptSandboxContext,
        *,
        profile: TaskProfile,
        branch: str | None = None,
        step_name: str = "",
        verbose: bool = False,
        output_fn: OutputFn = None,
        source: TaskSource | None = None,
        spend_signal_id: str | None = None,
        ai_stage: str | None = None,
        ai_agent_name: str | None = None,
        on_task_run_created: Callable[[TaskRun], Awaitable[None]] | None = None,
        before_task_dispatch: Callable[[UUID], dict[str, JsonValue] | None] | None = None,
        origin_key: str | None = None,
        max_poll_seconds: int | None = None,
        poll_deadline: float | None = None,
        workflow_id_prefix: str | None = None,
        mcp_credential_owner_id: int | None = None,
        mcp_gateway_server_ids: list[str] | None = None,
        mcp_tool_allowlist: list[str] | None = None,
        output_schema: dict[str, Any] | None = None,
        analytics_query_context: list[dict[str, object]] | None = None,
        files: Sequence[SessionFile] = (),
    ) -> tuple[MultiTurnSession, str]:
        """Start a multi-turn sandbox session and return the first raw agent response.

        `before_task_dispatch` runs inside the task creation transaction.
        `on_task_run_created` runs after dispatch; see `start` for the distinction.

        `max_poll_seconds` caps each turn's poll budget — see the field docstring.

        `mcp_credential_owner_id` names the person whose MCP Store grants the run may
        mount. It is separate from the acting user in `context`: the sandbox still acts
        as the acting user, but grants are personal, so a run with no owner mounts none.

        `mcp_gateway_server_ids` narrows the run's mounts to the listed gateway servers
        regardless of grant scope (a scout's per-scout selection). None leaves them
        unfiltered; an empty list mounts nothing.

        `mcp_tool_allowlist` stamps the PostHog MCP tools the run picked. The API refuses a
        write that no held tool calls. None leaves the run on its token scopes alone.

        `files` go into the sandbox before the first turn, and the first prompt lists
        their paths. Use them for text too long for the agent to pass on itself, such as
        the task of a sub-agent.
        """
        if poll_deadline is not None and time.monotonic() >= poll_deadline:
            raise TimeoutError("The case time budget expired before the initial turn")
        task, task_run = await create_task_and_trigger(
            prompt,
            context,
            profile=profile,
            branch=branch,
            step_name=step_name,
            source=source,
            spend_signal_id=spend_signal_id,
            ai_stage=ai_stage,
            ai_agent_name=ai_agent_name,
            workflow_id_prefix=workflow_id_prefix,
            mcp_credential_owner_id=mcp_credential_owner_id,
            mcp_gateway_server_ids=mcp_gateway_server_ids,
            mcp_tool_allowlist=mcp_tool_allowlist,
            before_task_dispatch=before_task_dispatch,
            origin_key=origin_key,
            output_schema=output_schema,
            analytics_query_context=analytics_query_context,
            files=files,
        )
        logger.info("multi_turn: started task=%s run=%s step=%s", task.id, task_run.id, step_name or "unknown")
        # Get session's parent workflow to send heartbeats to keep the agent alive while waiting for turns.
        # Recomputed from the prefix we just passed (not read from the row) so a dispatch deferred by
        # transaction.on_commit can't leave us with the default id here.
        workflow_id = TaskRun.get_workflow_id(task.id, task_run.id, workflow_id_prefix)
        client = await async_connect()
        workflow_handle = client.get_workflow_handle(workflow_id)
        session = cls(
            task=task,
            task_run=task_run,
            verbose=verbose,
            output_fn=output_fn,
            max_poll_seconds=max_poll_seconds,
            poll_deadline=poll_deadline,
            _workflow_handle=workflow_handle,
        )
        if on_task_run_created is not None:
            try:
                await on_task_run_created(task_run)
            except (Exception, asyncio.CancelledError) as e:
                # The TaskRun + sandbox workflow are already spawned. If the hook fails
                # (e.g. the caller's bridge-row insert hits a transient DB error), tear the
                # session down so we don't leak a running workflow/sandbox, then propagate.
                # CancelledError (BaseException, e.g. Temporal activity timeout) is caught too,
                # else the run stays IN_PROGRESS forever. Shield so the failure signal still
                # lands if the cancel re-fires mid-cleanup.
                await asyncio.shield(session.end(status="failed", error=str(e)))
                raise
        started_at = time.monotonic()
        try:
            turn = await poll_for_turn(
                task_run,
                verbose=verbose,
                output_fn=output_fn,
                workflow_handle=workflow_handle,
                max_poll_seconds=max_poll_seconds,
                poll_deadline=poll_deadline,
            )
            session.log_lines_seen = turn.total_lines
            session.printed_lines = turn.printed_lines
            session.last_full_log = turn.full_log or ""
            logger.info(
                "multi_turn: initial turn completed run=%s duration=%.2fs",
                task_run.id,
                time.monotonic() - started_at,
            )
        except (Exception, asyncio.CancelledError) as e:
            # The session + sandbox workflow are already spawned, but `start_raw()` is about to
            # raise so the caller never receives the session to run its own teardown. End it
            # here so a first-turn poll failure (or a Temporal timeout, which raises
            # CancelledError — a BaseException) doesn't leave the run wedged in IN_PROGRESS.
            # Shield so the failure signal still lands if the cancel re-fires mid-cleanup.
            await asyncio.shield(session.end(status="failed", error=str(e), error_type=turn_failure_error_type(e)))
            raise
        return session, turn.last_message

    async def send_followup(
        self,
        message: str,
        model: type[_ModelT],
        *,
        label: str = "",
        validation_context: dict[str, object] | None = None,
        json_retry_prompt: str | None = None,
        max_json_retries: int = 1,
        fallback_from_text: Callable[[str], _ModelT] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> _ModelT:
        """Correct invalid structured output on the same session, within the caller's retry budget."""
        if max_json_retries < 0:
            raise ValueError("max_json_retries must not be negative")
        retry_count = 0
        turn_message = message
        turn_label = label
        while True:
            last_message = await self.send_followup_raw(turn_message, label=turn_label)
            try:
                return self._parse_and_validate(
                    last_message, model, label=turn_label or "followup", validation_context=validation_context
                )
            except ValueError as error:
                if json_retry_prompt is None or retry_count >= max_json_retries:
                    if fallback_from_text is not None:
                        logger.warning(
                            "multi_turn: salvaging followup text for run=%s label=%s", self.task_run.id, label
                        )
                        return fallback_from_text(last_message)
                    raise
                retry_count += 1
                logger.warning(
                    "multi_turn: followup did not validate against %s for run=%s label=%s, "
                    "asking for corrected JSON (retry %d/%d, %s)",
                    model.__name__,
                    self.task_run.id,
                    label,
                    retry_count,
                    max_json_retries,
                    type(error).__name__,
                )
                turn_message = _json_correction_prompt(json_retry_prompt, error, output_schema)
                turn_label = f"{label or 'followup'} json retry {retry_count}"

    async def send_followup_raw(
        self,
        message: str,
        *,
        label: str = "",
    ) -> str:
        """Send a follow-up message and return the agent's raw response text."""
        if not self._workflow_handle:
            raise RuntimeError("Workflow handle is not available in this session.")
        started_at = time.monotonic()
        last_message = await self._send_and_poll(message, label=label, attempt=1)
        if last_message is None:
            # First attempt was an empty end_turn. Resend with a small nudge to keep the agent going
            retry_message = message + _EMPTY_TURN_RETRY_NUDGE
            last_message = await self._send_and_poll(retry_message, label=label, attempt=2)
            if last_message is None:
                # If the follow-up didn't help - raise
                raise EmptyAgentTurnError(
                    f"Agent produced empty end_turn twice for run={self.task_run.id} label={label}",
                    total_lines=self.log_lines_seen,
                    printed_lines=self.printed_lines,
                )
        logger.info(
            "multi_turn: followup completed run=%s label=%s duration=%.2fs",
            self.task_run.id,
            label,
            time.monotonic() - started_at,
        )
        return last_message

    async def _send_and_poll(self, message: str, *, label: str, attempt: int) -> str | None:
        """Signal the followup and poll for the next turn. Returns None on empty end_turn."""
        assert self._workflow_handle is not None
        self._last_turn_error_type = None
        if self.poll_deadline is not None and time.monotonic() >= self.poll_deadline:
            raise TimeoutError("The case time budget expired before the next turn")
        await self._workflow_handle.signal(ProcessTaskWorkflow.send_followup_message, message)
        logger.info(
            "multi_turn: sent followup run=%s label=%s attempt=%d",
            self.task_run.id,
            label,
            attempt,
        )
        try:
            turn = await poll_for_turn(
                self.task_run,
                skip_lines=self.log_lines_seen,
                printed_lines=self.printed_lines,
                verbose=self.verbose,
                output_fn=self.output_fn,
                workflow_handle=self._workflow_handle,
                max_poll_seconds=self.max_poll_seconds,
                poll_deadline=self.poll_deadline,
            )
            self.log_lines_seen = turn.total_lines
            self.printed_lines = turn.printed_lines
            self.last_full_log = turn.full_log or ""
            return turn.last_message
        except AgentTurnRefused as e:
            self.log_lines_seen = e.total_lines
            self.printed_lines = e.printed_lines
            self._last_turn_error_type = turn_failure_error_type(e)
            raise
        # Catch empty turns, raise everything else
        except EmptyAgentTurnError as e:
            # Advance log offsets to read from the current tail instead of re-reading the empty-turn lines
            self.log_lines_seen = e.total_lines
            self.printed_lines = e.printed_lines
            logger.exception(
                "multi_turn: empty end_turn run=%s label=%s attempt=%d — will %s",
                self.task_run.id,
                label,
                attempt,
                "retry once" if attempt == 1 else "give up",
            )
            if self.output_fn:
                action = "retrying..." if attempt == 1 else "giving up"
                self.output_fn(f"Agent returned empty response for {label or 'followup'}, {action}")
            return None

    @property
    def workflow_handle(self) -> WorkflowHandle:
        """The parent workflow's handle. Raises when the session was built without one."""
        if self._workflow_handle is None:
            raise RuntimeError("Workflow handle is not available in this session.")
        return self._workflow_handle

    @staticmethod
    def _parse_and_validate(
        text: str, model: type[_ModelT], label: str, validation_context: dict[str, object] | None = None
    ) -> _ModelT:
        """Extract JSON from agent text and validate against a Pydantic model."""
        json_data = extract_json_from_text(text=text, label=label, required_keys=_required_model_keys(model))
        try:
            return model.model_validate(json_data, context=validation_context)
        except ValidationError as error:
            failure = AgentOutputValidationError(error, model)
        # Raise outside the handler so rejected input cannot survive in the exception chain.
        raise failure

    async def end(self, *, status: str = "completed", error: str | None = None, error_type: str | None = None) -> None:
        """Signal the workflow to shut down, recording `status` as the terminal TaskRun state.

        Pass `status="failed"` (with an `error` message) when ending because of an error, so
        the underlying `TaskRun` isn't recorded as `completed` — otherwise failed runs corrupt
        run-status metrics and mislead operational triage.
        """
        if not self._workflow_handle:
            raise RuntimeError("Workflow handle is not available in this session.")
        if error_type is None and status == "failed":
            error_type = self._last_turn_error_type
        try:
            if error_type is not None:
                await asyncio.to_thread(record_run_failure_cause, self.task_run.id, error_type)
            await self._workflow_handle.signal(ProcessTaskWorkflow.complete_task, args=[status, error])
            logger.info("multi_turn: ended session run=%s status=%s", self.task_run.id, status)
        except Exception:
            logger.warning("multi_turn: failed to signal completion run=%s", self.task_run.id, exc_info=True)
