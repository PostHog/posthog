from __future__ import annotations

import re
import json
import time
import uuid
import shlex
import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Protocol

from temporalio.client import WorkflowFailureError

from posthog.dataclasses import frozen
from posthog.temporal.common.client import async_connect

from products.posthog_ai.backend.task_profiles import POSTHOG_AI
from products.tasks.backend.facade.agents import (
    CustomPromptSandboxContext,
    MultiTurnSession,
    TurnPollTimeout,
    create_task_and_trigger,
    poll_for_turn,
)
from products.tasks.backend.facade.api import get_task_run
from products.tasks.backend.facade.sandbox import get_sandbox_class_for_sandbox_id, sandbox_repo_path
from products.tasks.backend.facade.temporal import ProcessTaskWorkflow

from .config import GIT_CHANGES_CUT_NOTE, AgentArtifacts, SandboxedEvalCase
from .harness.providers import SandboxProviderStrategy

if TYPE_CHECKING:
    from temporalio.client import WorkflowHandle

    from products.tasks.backend.models import TaskRun

logger = logging.getLogger(__name__)

__all__ = ["run_eval_case"]

# Word-boundary matches so a tool title like "latest release" doesn't read as a
# test run, and "blueprint" doesn't read as a lint run. These artifacts feed the
# tests-pass / lint-pass scorers, so a false match is a scoring bug.
TEST_TITLE_RE = re.compile(r"\b(pytest|tests?)\b")
LINT_TITLE_RE = re.compile(r"\b(ruff|lint)\b")

WORKFLOW_COMPLETION_GRACE_SECONDS = 60
WORKFLOW_CANCELLATION_GRACE_SECONDS = 30
CASE_FINALIZATION_RESERVE_SECONDS = 120
SANDBOX_CHANGES_TIMEOUT_SECONDS = 30
SANDBOX_FILES_CHANGED_LIMIT = 500
SANDBOX_DIFF_LINE_LIMIT = 5000
SANDBOX_DIFF_CHAR_LIMIT = 50000
SANDBOX_FILES_CHANGED_BYTE_LIMIT = 128 * 1024
SANDBOX_DIFF_BYTE_LIMIT = 256 * 1024
SANDBOX_OUTPUT_BYTE_LIMIT = 512 * 1024
_SANDBOX_DIFF_MARKER = "__POSTHOG_EVAL_GIT_DIFF__"


class AgentNeverRanError(RuntimeError):
    """The agent failed before it did any work, so the case has no outcome to score.

    Raised so the engine records the case as an error and drops it from the aggregates. Scoring it
    instead would put a zero on every outcome scorer while ``exit_code_zero`` stayed at one, which
    reads as a model regression rather than the infrastructure failure it is.
    """


class WorkflowCleanupError(RuntimeError):
    pass


def agent_never_ran(artifacts: AgentArtifacts) -> bool:
    """Did the run fail before the agent did anything at all?

    An agent that errored after making tool calls has a partial outcome worth scoring. One that
    errored with no tool call behind it produced nothing, so its zeros describe the infrastructure
    rather than the model.

    Keyed off ``exit_code`` rather than ``stderr`` because both terminal failure channels set a
    non-zero exit code, but only a ``session/update`` error also fills ``stderr``. A terminal
    ``_posthog/error`` (the channel a provider 403 lands on) leaves ``stderr`` empty, so a
    ``stderr`` check would score it instead of excluding it.
    """
    return artifacts.exit_code != 0 and artifacts.tool_call_count == 0


async def _wait_for_workflow_terminal(handle: WorkflowHandle, timeout_seconds: int) -> bool:
    try:
        await asyncio.wait_for(handle.result(), timeout=timeout_seconds)
    except TimeoutError:
        return False
    except WorkflowFailureError:
        # Cancellation and workflow failure are terminal states. The workflow's
        # finally block has run before Temporal publishes either result.
        return True
    except Exception:
        logger.warning("Could not confirm eval workflow completion", exc_info=True)
        return False
    return True


async def _finish_workflow(handle: WorkflowHandle, *, status: str, reason: str | None) -> bool:
    """Request a terminal state and wait for the workflow's sandbox cleanup."""
    signaled = False
    try:
        await handle.signal(ProcessTaskWorkflow.complete_task, args=[status, reason])
        signaled = True
    except Exception:
        logger.warning("Could not signal eval workflow status=%s", status, exc_info=True)

    if signaled and await _wait_for_workflow_terminal(handle, WORKFLOW_COMPLETION_GRACE_SECONDS):
        return True

    try:
        await handle.cancel()
    except Exception:
        logger.warning("Could not cancel eval workflow after status=%s", status, exc_info=True)

    return await _wait_for_workflow_terminal(handle, WORKFLOW_CANCELLATION_GRACE_SECONDS)


@frozen
class EvalCaseResult:
    artifacts: AgentArtifacts
    trace_id: str = ""
    raw_log: str = ""
    turn_logs: list[str] | None = None
    """One cumulative-log slice per completed turn, when the case ran multi-turn.

    Slice ``i`` covers turn ``i + 1`` — that turn's prompt, tool calls, and
    ``end_turn``. ``None`` for single-turn cases and for any case whose log
    lines could not be split (malformed lines); scorers self-skip on it."""


class SandboxedCaseRunner(Protocol):
    async def __call__(
        self,
        case: SandboxedEvalCase,
        context: CustomPromptSandboxContext,
        *,
        provider: SandboxProviderStrategy,
        on_cleanup: Callable[[], Awaitable[None]] | None = None,
        timeout_seconds: float | None = None,
        on_poll_timeout: Callable[[TurnPollTimeout], None] | None = None,
    ) -> EvalCaseResult: ...


async def _report_cleanup(on_cleanup: Callable[[], Awaitable[None]] | None) -> None:
    if on_cleanup is not None:
        try:
            await on_cleanup()
        except Exception:
            logger.warning("Could not report eval cleanup progress", exc_info=True)


async def run_eval_case(
    case: SandboxedEvalCase,
    context: CustomPromptSandboxContext,
    *,
    provider: SandboxProviderStrategy,
    on_cleanup: Callable[[], Awaitable[None]] | None = None,
    timeout_seconds: float | None = None,
    on_poll_timeout: Callable[[TurnPollTimeout], None] | None = None,
) -> EvalCaseResult:
    """Run an eval case using the full Task -> temporal workflow -> log polling pipeline.

    The function returns only after the workflow has reached a terminal state, so
    its sandbox cleanup cannot lag behind a successful case. Failures and caller
    cancellation preserve their original outcome even when cleanup cannot be
    confirmed.
    """
    trace_id = str(uuid.uuid4())
    logger.info("Starting eval case '%s' (trace=%s) with prompt: %.100s...", case.name, trace_id, case.prompt)
    start = time.monotonic()
    poll_deadline = (
        start + timeout_seconds - min(CASE_FINALIZATION_RESERVE_SECONDS, timeout_seconds / 4)
        if timeout_seconds is not None
        else None
    )
    # The helpers mutate this in place as they provision, so the except/finally
    # blocks can finish the workflow and clean up the task even when a turn
    # raises before the helpers return.
    state = _CaseRunState()
    completion_task: asyncio.Task[bool] | None = None
    try:
        # Eval is a test harness — direct use of internals (instead of MTS) is intentional:
        # the agent isn't asked for structured JSON, and we need full_log for artifact parsing.
        if case.followups:
            full_log, turn_logs = await _run_multi_turn_case(
                case, context, state, provider=provider, poll_deadline=poll_deadline
            )
        else:
            full_log, turn_logs = await _run_single_turn_case(
                case, context, state, provider=provider, poll_deadline=poll_deadline
            )
        # Both helpers set task_id and handle before their first poll, so a clean
        # return guarantees they are populated.
        assert state.task_id is not None and state.handle is not None

        duration = time.monotonic() - start
        logger.info("Eval case '%s' completed in %.1fs, log size=%d", case.name, duration, len(full_log))
        artifacts = _parse_artifacts_from_log(full_log, duration, agent_finished=True)
        artifacts = await _with_sandbox_changes(artifacts, state.run_id, context)
        completion_task = asyncio.create_task(_finish_workflow(state.handle, status="completed", reason=None))
        await _report_cleanup(on_cleanup)
        cleanup_confirmed = await asyncio.shield(completion_task)
        if not cleanup_confirmed:
            raise WorkflowCleanupError(
                f"Eval case '{case.name}' finished, but its workflow cleanup could not be confirmed"
            )
        return EvalCaseResult(artifacts=artifacts, trace_id=trace_id, raw_log=full_log, turn_logs=turn_logs)
    except (Exception, asyncio.CancelledError) as e:
        # CancelledError is how the caller's asyncio.wait_for timeout reaches this
        # coroutine; catch it explicitly so we can stop the workflow, then re-raise.
        duration = time.monotonic() - start
        logger.exception("Eval case '%s' failed after %.1fs: %s", case.name, duration, e)
        if isinstance(e, TurnPollTimeout) and on_poll_timeout is not None:
            on_poll_timeout(e)
        cleanup_confirmed = False
        # A case timeout can arrive while successful workflow cleanup is
        # already running. Let that bounded task settle instead of sending a
        # conflicting failed completion signal.
        if completion_task is None and state.handle is not None and not isinstance(e, WorkflowCleanupError):
            completion_task = asyncio.create_task(
                _finish_workflow(state.handle, status="failed", reason=f"eval case '{case.name}' failed: {e}")
            )
        try:
            if not isinstance(e, asyncio.CancelledError):
                await _report_cleanup(on_cleanup)
        finally:
            if completion_task is not None:
                cleanup_confirmed = await asyncio.shield(completion_task)
            if state.handle is not None and not cleanup_confirmed:
                logger.warning("Eval workflow cleanup could not be confirmed for case '%s'", case.name)
        raise
    finally:
        if state.task_id is not None:
            try:
                await asyncio.to_thread(provider.cleanup_case, str(state.task_id))
            except Exception:
                logger.warning("Provider cleanup failed for eval task %s", state.task_id, exc_info=True)


@frozen(frozen=False)
class _CaseRunState:
    """Provisioning state a turn helper fills in before it can raise.

    ``run_eval_case`` owns this and reads it in its cleanup paths, so a turn
    that raises mid-poll still has its task and workflow handle reachable for
    the failure signal and provider sweep.
    """

    task_id: uuid.UUID | None = None
    handle: WorkflowHandle | None = None
    run_id: uuid.UUID | None = None


async def _run_single_turn_case(
    case: SandboxedEvalCase,
    context: CustomPromptSandboxContext,
    state: _CaseRunState,
    *,
    provider: SandboxProviderStrategy,
    poll_deadline: float | None = None,
) -> tuple[str, list[str] | None]:
    """The historical one-prompt path: create, poll once, return the full log."""
    task_run = await create_task_and_trigger(case.prompt, context, step_name=case.name, profile=POSTHOG_AI)
    state.task_id = task_run.task_id
    state.run_id = task_run.run_id
    provider.register_task(str(task_run.task_id))
    # Handle to the case's workflow so a timeout/error can shut the agent down.
    client = await async_connect()
    state.handle = client.get_workflow_handle(task_run.workflow_id)
    turn = await poll_for_turn(
        task_run,
        verbose=True,
        output_fn=lambda msg: logger.info("agent: %s", msg),
        workflow_handle=state.handle,
        poll_deadline=poll_deadline,
    )
    logger.info("Eval case '%s' turn 1/1: last_message=%.200s", case.name, turn.last_message or "(none)")
    return turn.full_log or "", None


async def _run_multi_turn_case(
    case: SandboxedEvalCase,
    context: CustomPromptSandboxContext,
    state: _CaseRunState,
    *,
    provider: SandboxProviderStrategy,
    poll_deadline: float | None = None,
) -> tuple[str, list[str] | None]:
    """Run ``case.prompt`` plus every follow-up in one agent session.

    ``session.end()`` only signals completion, so the caller still finishes the
    workflow through ``_finish_workflow`` like any other case.
    """

    async def task_created(task_run: TaskRun) -> None:
        state.task_id = task_run.task_id
        state.run_id = task_run.id
        provider.register_task(str(task_run.task_id))
        client = await async_connect()
        state.handle = client.get_workflow_handle(task_run.get_workflow_id(task_run.task_id, task_run.id))

    session, _ = await MultiTurnSession.start_raw(
        prompt=case.prompt,
        context=context,
        step_name=case.name,
        profile=POSTHOG_AI,
        verbose=True,
        output_fn=lambda msg: logger.info("agent: %s", msg),
        poll_deadline=poll_deadline,
        on_task_run_created=task_created,
    )
    state.task_id = session.task.id
    state.run_id = session.task_run.id
    state.handle = session.workflow_handle
    # One entry per completed turn: the line count of the cumulative log at that
    # turn's end. Turn 1 starts at line 0; turn i's lines sit between marks[i-1]
    # and marks[i].
    line_marks = [session.log_lines_seen]
    for followup in case.followups:
        await session.send_followup_raw(followup, label=f"{case.name} followup")
        line_marks.append(session.log_lines_seen)
    return session.last_full_log, _slice_turn_logs(session.last_full_log, line_marks)


def _slice_turn_logs(full_log: str, line_marks: list[int]) -> list[str] | None:
    """Split a cumulative JSONL session log into one slice per turn.

    ``line_marks[i]`` is the total line count when turn ``i + 1`` ended, so turn
    ``i + 1``'s slice is the lines between ``marks[i - 1]`` and ``marks[i]``
    (turn 1 starts at line 0). The session log cursor counts only non-blank,
    JSON-parseable lines, so a file that splits differently would produce wrong
    slices; return ``None`` and let turn scorers skip rather than grade a
    misaligned slice.
    """
    lines: list[str] = []
    for raw_line in full_log.strip().split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError:
            logger.warning("Multi-turn eval log holds a malformed line; turn slicing unavailable")
            return None
        lines.append(line)
    if not line_marks or line_marks[-1] > len(lines):
        logger.warning(
            "Multi-turn eval log line marks (%s) exceed the parsed line count (%d); turn slicing unavailable",
            line_marks,
            len(lines),
        )
        return None
    bounds = [0, *line_marks]
    return ["\n".join(lines[bounds[i] : bounds[i + 1]]) for i in range(len(line_marks))]


def _case_repository(context: CustomPromptSandboxContext) -> str | None:
    return context.repository or (context.repositories[0] if context.repositories else None)


async def _with_sandbox_changes(
    artifacts: AgentArtifacts, run_id: uuid.UUID | None, context: CustomPromptSandboxContext
) -> AgentArtifacts:
    if run_id is None:
        return artifacts
    try:
        repository = _case_repository(context)
        if not repository:
            return artifacts
        changes = await asyncio.wait_for(
            asyncio.to_thread(_read_sandbox_changes, run_id, context.team_id, repository),
            timeout=SANDBOX_CHANGES_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.warning("Could not read the sandbox's git changes for run %s", run_id, exc_info=True)
        return artifacts
    if changes is None:
        return artifacts
    files_changed, git_diff = changes
    return artifacts.model_copy(update={"files_changed": files_changed, "git_diff": git_diff})


def _read_sandbox_changes(run_id: uuid.UUID, team_id: int, repository: str) -> tuple[list[str], str] | None:
    run = get_task_run(run_id, team_id=team_id)
    sandbox_id = run.state.get("sandbox_id") if run is not None else None
    if not sandbox_id:
        return None
    sandbox = get_sandbox_class_for_sandbox_id(str(sandbox_id)).get_by_id(str(sandbox_id))
    result = sandbox.execute_in_task_filesystem(
        _sandbox_changes_command(repository),
        timeout_seconds=SANDBOX_CHANGES_TIMEOUT_SECONDS,
        max_output_bytes=SANDBOX_OUTPUT_BYTE_LIMIT,
    )
    if result.exit_code != 0:
        logger.warning("Reading the sandbox's git changes exited %s", result.exit_code)
        return None
    return _parse_sandbox_changes(result.stdout)


SANDBOX_GIT_ENVIRONMENT = (
    "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0 GIT_NO_LAZY_FETCH=1"
)
SANDBOX_GIT_OPTIONS = (
    "-c core.hooksPath=/dev/null -c core.fsmonitor=false -c core.attributesFile=/dev/null"
    " -c core.pager=cat -c diff.external= -c diff.submodule=short"
)
_GIT_SUCCEEDED = 'status=${PIPESTATUS[0]}; [ "$status" = 0 ] || [ "$status" = 141 ] || exit 1'
SANDBOX_DIFF_OPTIONS = "--no-ext-diff --no-textconv --ignore-submodules"


def _sandbox_changes_command(repository: str) -> str:
    return "\n".join(
        [
            f"cd {shlex.quote(sandbox_repo_path(repository))} || exit 1",
            SANDBOX_GIT_ENVIRONMENT,
            f'set -- --work-tree="$PWD" {SANDBOX_GIT_OPTIONS}',
            'while IFS= read -r key; do case "$key" in *=*) exit 1 ;; esac;'
            ' if [ -n "$key" ]; then set -- "$@" -c "$key="; fi; done <<__EVAL_GIT_FILTERS__',
            "$(git config --name-only --get-regexp '^filter\\.' 2>/dev/null)",
            "__EVAL_GIT_FILTERS__",
            'git "$@" add --all --intent-to-add || exit 1',
            'base=$(git "$@" merge-base HEAD refs/remotes/origin/HEAD 2>/dev/null'
            " || git \"$@\" merge-base HEAD '@{upstream}' 2>/dev/null"
            ' || git "$@" rev-parse HEAD) || exit 1',
            f'git "$@" diff {SANDBOX_DIFF_OPTIONS} --name-only "$base"'
            f" | head -n {SANDBOX_FILES_CHANGED_LIMIT + 1} | head -c {SANDBOX_FILES_CHANGED_BYTE_LIMIT}",
            _GIT_SUCCEEDED,
            f"echo {_SANDBOX_DIFF_MARKER}",
            f'git "$@" diff {SANDBOX_DIFF_OPTIONS} "$base"'
            f" | head -n {SANDBOX_DIFF_LINE_LIMIT + 1} | head -c {SANDBOX_DIFF_BYTE_LIMIT}",
            _GIT_SUCCEEDED,
        ]
    )


def _parse_sandbox_changes(stdout: str) -> tuple[list[str], str]:
    names, _, diff = stdout.partition(f"{_SANDBOX_DIFF_MARKER}\n")
    files_changed = [name.strip() for name in names.splitlines() if name.strip()]
    cuts: list[str] = []
    if len(files_changed) > SANDBOX_FILES_CHANGED_LIMIT:
        files_changed = files_changed[:SANDBOX_FILES_CHANGED_LIMIT]
        cuts.append(f"the file list after {SANDBOX_FILES_CHANGED_LIMIT} paths")
    diff_lines = diff.splitlines(keepends=True)
    if len(diff_lines) > SANDBOX_DIFF_LINE_LIMIT:
        diff = "".join(diff_lines[:SANDBOX_DIFF_LINE_LIMIT])
        cuts.append(f"the diff after {SANDBOX_DIFF_LINE_LIMIT} lines")
    if len(diff) > SANDBOX_DIFF_CHAR_LIMIT:
        diff = diff[:SANDBOX_DIFF_CHAR_LIMIT]
        cuts.append(f"the diff after {SANDBOX_DIFF_CHAR_LIMIT} characters")
    if cuts:
        logger.warning("Cut the sandbox's git changes: %s", ", ".join(cuts))
        diff = f"{diff}\n{GIT_CHANGES_CUT_NOTE}{', '.join(cuts)}]\n"
    return files_changed, diff


def _parse_artifacts_from_log(log_content: str, duration_seconds: float, agent_finished: bool) -> AgentArtifacts:
    """Extract scoring artifacts from JSONL agent logs."""
    tool_outputs: list[dict] = []
    agent_errors: list[str] = []
    has_error = False

    for line in log_content.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue

        notification = entry.get("notification")
        if not isinstance(notification, dict):
            continue

        # Check for errors
        if notification.get("method") == "_posthog/error":
            has_error = True

        if notification.get("method") != "session/update":
            continue

        params = notification.get("params")
        update = params.get("update") if isinstance(params, dict) else None
        if not isinstance(update, dict):
            continue

        session_update = update.get("sessionUpdate")
        if session_update in {"tool_call", "tool_call_update"}:
            tool_outputs.append(update)
        # The agent-server reports its own failures here, and every `errorType` it emits means the
        # run failed rather than the model answering badly. Without this the case looks clean:
        # the workflow still finishes, so `exit_code` stays 0 and only the outcome scorers move.
        if session_update == "error":
            has_error = True
            agent_errors.append(str(update.get("message") or update.get("errorType") or "agent error"))

    # Extract git diff, file changes, test results from tool outputs
    git_diff = ""
    files_changed: list[str] = []
    test_output = ""
    test_exit_code: int | None = None
    lint_output = ""
    lint_exit_code: int | None = None
    agent_output = ""

    for tool in tool_outputs:
        title = (tool.get("title") or "").lower()
        content = tool.get("content")
        text = ""
        if isinstance(content, dict) and content.get("type") == "text":
            text = content.get("text", "")
        elif isinstance(content, str):
            text = content

        # Detect git diff output
        if "git diff" in title and text:
            git_diff = text

        # Detect git status / changed files
        if ("git diff --name-only" in title or "git status" in title) and text:
            files_changed.extend(f.strip() for f in text.splitlines() if f.strip())

        # Detect test runs
        if TEST_TITLE_RE.search(title) and text:
            test_output = text
            # Infer exit code from pytest output patterns
            if "passed" in text and "failed" not in text and "error" not in text.lower():
                test_exit_code = 0
            elif "failed" in text or "error" in text.lower():
                test_exit_code = 1

        # Detect lint runs
        if LINT_TITLE_RE.search(title) and text:
            lint_output = text
            if "All checks passed" in text or not text.strip():
                lint_exit_code = 0
            else:
                lint_exit_code = 1

        # Accumulate all tool output for general context
        if text:
            agent_output += text + "\n"

    return AgentArtifacts(
        exit_code=0 if agent_finished and not has_error else 1,
        stdout=agent_output[:10000],
        stderr="\n".join(agent_errors)[:5000],
        git_diff=git_diff,
        files_changed=files_changed,
        test_exit_code=test_exit_code,
        test_output=test_output[:5000],
        lint_exit_code=lint_exit_code,
        lint_output=lint_output[:5000],
        tool_call_count=len(tool_outputs),
        duration_seconds=duration_seconds,
    )
