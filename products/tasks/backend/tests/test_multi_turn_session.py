import json
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from django.db import OperationalError, transaction

from asgiref.sync import sync_to_async
from parameterized import parameterized
from pydantic import BaseModel, Field, JsonValue, ValidationInfo, field_validator
from temporalio.service import RPCError, RPCStatusCode

from posthog.models import Integration, Organization, Team
from posthog.models.user import User
from posthog.storage.object_storage import ObjectStorageError

from products.tasks.backend.facade import agents as agents_facade
from products.tasks.backend.facade.api import _public_task_run_state
from products.tasks.backend.facade.contracts import SessionFile
from products.tasks.backend.facade.profiles import GithubAccess, get_task_profile
from products.tasks.backend.logic.services.custom_prompt_internals import (
    AgentError,
    AgentTurnFailed,
    CustomPromptSandboxContext,
    EmptyAgentTurnError,
    RepositoryContextUnavailable,
    SandboxRunFailed,
    TurnPollResult,
    TurnPollTimeout,
    _create_task_and_trigger,
    _extract_agent_error,
    create_task_and_trigger,
    poll_for_turn,
)
from products.tasks.backend.logic.services.custom_prompt_multi_turn_runner import (
    _EMPTY_TURN_RETRY_NUDGE,
    AgentOutputValidationError,
    MultiTurnSession,
    turn_failure_error_type,
)
from products.tasks.backend.logic.services.startup_failure import AgentStartupFailed
from products.tasks.backend.models import Task, TaskRun
from products.tasks.backend.tests.agent_log_fixtures import (
    FakeTaskRun,
    _agent_error_line,
    _agent_message_chunk_line,
    _agent_message_line,
    _console_line,
    _cost_less_usage_update_line,
    _end_turn_line,
    _pi_compaction_lines,
    _pi_event_line,
    _pi_text_line,
    _pi_turn_completed_line,
    _progress_line,
    _refusal_line,
    _structured_output_line,
    _tool_call_line,
    _usage_update_line,
    _user_message_line,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


USER = get_task_profile("user")

_BUDGET_STOP_LINE = json.dumps(
    {"notification": {"result": {"stopReason": "cancelled", "_meta": {"interruptReason": "budget_exhausted"}}}}
)
_REJECTED_REFUSAL_LINE = _refusal_line("upstream_request_rejected")


class _Resp(BaseModel):
    value: str


class _DefaultedResp(BaseModel):
    values: list[str] = Field(default_factory=list)


class _MappingResp(BaseModel):
    values: dict[str, int]


class _InternalResp(_Resp):
    internal_value: bool = False


class _ContextResp(_Resp):
    @field_validator("value")
    @classmethod
    def value_matches_context(cls, value: str, info: ValidationInfo) -> str:
        if info.context is None or value != info.context["expected_value"]:
            raise ValueError("value must match the validation context")
        return value


class TestPollForTurnEmptyEndTurn:
    @pytest.mark.asyncio
    async def test_raises_empty_agent_turn_error_with_offsets(self):
        """poll_for_turn must translate the _check_logs empty-end_turn flag into a
        typed exception so the caller can retry instead of polling until timeout."""
        turn_1 = [_agent_message_line("first"), _end_turn_line()]
        turn_2_empty = [_user_message_line("prompt"), _end_turn_line()]
        log = "\n".join(turn_1 + turn_2_empty)
        skip = len(turn_1)
        fake_task_run = FakeTaskRun()

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS",
                0,
            ),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            with pytest.raises(EmptyAgentTurnError) as exc_info:
                await poll_for_turn(fake_task_run, skip_lines=skip)

        # Carries log offsets so the caller can resume from the tail on retry
        # instead of re-streaming already-printed lines.
        assert exc_info.value.total_lines == len(turn_1) + len(turn_2_empty)
        assert exc_info.value.printed_lines >= 0

    @pytest.mark.asyncio
    async def test_structured_output_tool_call_is_the_turn_message(self):
        turn_1 = [_structured_output_line({"word": "alpha"}), _end_turn_line()]
        turn_2 = [_user_message_line("next"), _structured_output_line({"word": "beta", "count": 2}), _end_turn_line()]
        log = "\n".join(turn_1 + turn_2)
        fake_task_run = FakeTaskRun()

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=len(turn_1))

        assert json.loads(turn.last_message) == {"word": "beta", "count": 2}

    @parameterized.expand(
        [
            ("commentary_then_end_turn", [_agent_message_line("Checking the repo"), _end_turn_line()]),
            ("empty_end_turn", [_usage_update_line(0), _end_turn_line()]),
        ]
    )
    @pytest.mark.asyncio
    async def test_end_turn_returns_a_saved_finish_report(self, _name: str, turn_lines: list[str]) -> None:
        log = "\n".join([_user_message_line("initial prompt"), *turn_lines])
        fake_task_run = FakeTaskRun(status="completed", finish_report="Weekly report")

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=0)

        assert turn.last_message == "Weekly report"

    @pytest.mark.asyncio
    async def test_text_before_end_turn_across_polls_is_not_empty(self):
        """When agent_message arrives in one poll and end_turn in the next, poll_for_turn
        must recognize the turn as complete — not raise EmptyAgentTurnError and cause a
        spurious retry."""
        turn_1 = [_agent_message_line("prev"), _end_turn_line()]
        # Current turn: prompt, then text (poll 1 sees this), then end_turn (poll 2 sees this).
        turn_2_with_text = [_user_message_line("next"), _agent_message_line("current-turn-text")]
        turn_2_end_turn = [_end_turn_line()]
        skip = len(turn_1)
        # Log grows monotonically across polls — first poll has no end_turn yet,
        # second poll appends it after the agent_message of poll 1 has already advanced
        # the cursor past it.
        logs = [
            "\n".join(turn_1 + turn_2_with_text),
            "\n".join(turn_1 + turn_2_with_text + turn_2_end_turn),
        ]
        poll_iter = iter(logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter)

        # Poll 1 returns (False, text, ...) — falls through to the TaskRun refresh
        # to check for terminal status. Patch it to a running status so the loop continues.
        fake_task_run = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=skip)
        assert turn.last_message == "current-turn-text"
        assert turn.total_lines == len(turn_1) + len(turn_2_with_text) + len(turn_2_end_turn)

    @pytest.mark.asyncio
    async def test_poll_handles_s3_shrink_then_recovery_without_duplicates(self):
        """End-to-end regression: if S3 briefly serves a truncated log between polls,
        cursor clamps in poll_for_turn + _stream_new_lines must prevent already-streamed
        lines from being re-emitted or re-parsed when the log recovers."""
        # Poll 1: user_message only (turn in progress).
        # Poll 2: S3 truncated (1 line instead of 2).
        # Poll 3: full turn visible — agent_message + end_turn appended.
        poll_1_lines = [_user_message_line("prompt"), _agent_message_line("partial-thought")]
        poll_2_lines = [_user_message_line("prompt")]  # S3 shrunk — intentionally missing line 2
        poll_3_lines = [*poll_1_lines, _agent_message_line("final-answer"), _end_turn_line()]
        logs = ["\n".join(poll_1_lines), "\n".join(poll_2_lines), "\n".join(poll_3_lines)]
        poll_iter = iter(logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter)

        captured: list[str] = []
        fake_task_run = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=0, output_fn=captured.append, verbose=True)

        assert turn.last_message == "final-answer"
        # Every raw line streamed exactly once, in log order — no re-emission after the shrink.
        assert captured == poll_3_lines
        # Cursors settled on the final (recovered) line count, not the truncated one.
        assert turn.total_lines == len(poll_3_lines)
        assert turn.printed_lines == len(poll_3_lines)


class TestPollForTurnStaleSalvage:
    """When the SDK drops the closing end_turn after the agent's final message (cost left null,
    log goes quiet), poll_for_turn salvages the message on the timeout path — gated on the
    null-cost fingerprint, a non-terminal status, and STALE_TURN_SALVAGE_SECONDS of silence so a
    turn still emitting near the deadline isn't cut off. Tests patch the budget and floor small."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deadline", [None, 30.0])
    async def test_salvages_last_message_when_end_turn_never_arrives(self, deadline: float | None) -> None:
        # Final message + null-cost usage_update, no end_turn — the prod failure shape.
        log = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000)])
        fake = FakeTaskRun()
        now = [0.0]

        async def sleep(delay: float) -> None:
            now[0] += delay

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", side_effect=sleep),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.time.monotonic",
                side_effect=lambda: now[0],
            ),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0, poll_deadline=deadline)

        assert turn.last_message == "close-out summary"
        assert turn.total_lines == 2

    @pytest.mark.asyncio
    async def test_reads_completed_turn_on_the_final_poll_interval(self) -> None:
        now = [0.0]
        fake = FakeTaskRun()
        partial = _agent_message_line("working")
        complete = "\n".join([partial, _agent_message_line("done"), _end_turn_line()])

        async def sleep(delay: float) -> None:
            now[0] += delay

        def read(*args: object, **kwargs: object) -> str:
            return complete if now[0] >= 25 else partial

        with (
            patch("posthog.storage.object_storage.read", side_effect=read),
            patch("asyncio.sleep", side_effect=sleep),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.time.monotonic",
                side_effect=lambda: now[0],
            ),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, poll_deadline=25.0)
        assert turn.last_message == "done"
        assert turn.total_lines == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("slow_io", ["storage", "heartbeat"])
    async def test_recovers_after_io_exhausts_the_deadline(self, slow_io: str) -> None:
        now = [0.0]
        fake = FakeTaskRun()
        log = "\n".join([_agent_message_line("done"), _usage_update_line(165000)])
        reads = 0
        heartbeats = 0

        async def sleep(delay: float) -> None:
            now[0] += delay

        def read(*args: object, **kwargs: object) -> str:
            nonlocal reads
            reads += 1
            if slow_io == "storage" and reads == 2:
                now[0] += 60
            return log

        async def heartbeat(*args: object) -> None:
            nonlocal heartbeats
            heartbeats += 1
            if slow_io == "heartbeat" and heartbeats == 2:
                now[0] += 60

        handle = MagicMock(signal=AsyncMock(side_effect=heartbeat))
        with (
            patch("posthog.storage.object_storage.read", side_effect=read),
            patch("asyncio.sleep", side_effect=sleep),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.time.monotonic",
                side_effect=lambda: now[0],
            ),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, poll_deadline=30.0, workflow_handle=handle)
        assert turn.last_message == "done"
        assert turn.total_lines == 2

    @pytest.mark.asyncio
    async def test_final_poll_read_has_a_timeout(self) -> None:
        async def blocked_read(*args: object) -> None:
            await asyncio.Event().wait()

        with (
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.sync_to_async", return_value=blocked_read
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._refresh_task_run",
                new=AsyncMock(return_value=FakeTaskRun()),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.time",
                SimpleNamespace(monotonic=lambda: 0.0),
            ),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.FINAL_POLL_READ_SECONDS", 0.01),
        ):
            with pytest.raises(TurnPollTimeout):
                await asyncio.wait_for(poll_for_turn(FakeTaskRun(), poll_deadline=0.0), timeout=1)

    @pytest.mark.asyncio
    async def test_salvages_dropped_finalization_after_active_work(self):
        # Real work across several polls, then end_turn dropped — must still be salvaged. Uses the
        # REAL STALE_TURN_SALVAGE_SECONDS (deliberately not patched) against a 600s budget so a floor
        # set too close to the budget — which would reject a turn that works for minutes and only then
        # drops end_turn (the exact prod failure) — fails this test instead of silently regressing.
        work = [_agent_message_line("partial-1"), _usage_update_line()]
        more = [*work, _agent_message_line("partial-2"), _usage_update_line()]
        done = [*more, _agent_message_line("close-out summary"), _usage_update_line(165000)]
        # Grow for the first three polls (last new lines ~elapsed 30), then quiet to the 600s deadline.
        poll_logs = ["\n".join(work), "\n".join(more), "\n".join(done)]
        poll_iter = iter(poll_logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter, "\n".join(done))

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 600),
            # STALE_TURN_SALVAGE_SECONDS intentionally NOT patched — exercise the production floor.
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"
        assert turn.total_lines == len(done)

    @parameterized.expand(
        [
            ("single_network_audit", [_console_line("agentsh network events")]),
            (
                "audit_then_credential_refresh",
                [_console_line("agentsh network events"), _console_line("Refreshed sandbox credentials: github")],
            ),
            ("sandbox_output", [_console_line("npm install ...", method="_posthog/sandbox_output")]),
            ("setup_progress", [_console_line("cloning repo", method="_posthog/progress")]),
            ("session_log_gap", [_console_line("", method="_posthog/session_log_gap")]),
        ]
    )
    async def test_salvages_dropped_finalization_despite_trailing_console_lines(self, _name, trailing):
        # The prod failure shape: the agent emits its close-out + null-cost usage_update, then the relay
        # appends observability side-channels (agentsh network audit, credential refresh, stdout, setup
        # progress) AFTER the fingerprint while the turn hangs. The tail check must skip those and still
        # recognize the dropped finalization — otherwise the run hangs to the poll timeout and fails.
        log = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000), *trailing])
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"
        assert turn.total_lines == 2 + len(trailing)

    @pytest.mark.asyncio
    async def test_salvages_dropped_finalization_despite_side_channels_arriving_every_poll(self):
        # The prod failure shape that the single-static-log test above can't reach: the agent finishes
        # (close-out + null-cost usage_update) early, then the relay keeps trickling a NEW side-channel
        # line on every poll right up to the wall. The silence marker must ignore that transient growth
        # so STALE_TURN_SALVAGE_SECONDS clears and the finished turn is salvaged. If the marker counted
        # any line (the old behavior), each poll would reset it and the run would time out despite being
        # done — the systemic ~8-12% baseline / ~36% spike failure.
        base = [_agent_message_line("close-out summary"), _usage_update_line(165000)]
        logs = ["\n".join(base + [_console_line(f"agentsh network events {i}") for i in range(n)]) for n in range(6)]
        poll_iter = iter(logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter, logs[-1])

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 60),
            # Floor scaled to the tiny test budget: the agent falls silent (turn-relevant) after poll 1
            # at elapsed 10, so 50s of real silence accrues by the 60s wall and clears this 15s floor.
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"

    @pytest.mark.asyncio
    async def test_does_not_salvage_when_console_lines_follow_a_live_tail(self):
        # Trailing console noise must NOT manufacture a salvage when the agent's own tail isn't the
        # finalization fingerprint: here the last turn-relevant line is a bare agent_message (no
        # usage_update), so skipping the console lines still finds no fingerprint and the run times out.
        log = "\n".join([_agent_message_line("still working"), _console_line("agentsh network events")])
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deadline", [None, 25.0, 0.0])
    async def test_max_poll_seconds_overrides_module_budget(self, deadline: float | None) -> None:
        log = _agent_message_line("intermediate")
        fake = FakeTaskRun()
        now = [0.0]

        async def sleep(delay: float) -> None:
            now[0] += delay

        def read(*args: object, **kwargs: object) -> str:
            now[0] += 7
            return log

        with (
            patch("posthog.storage.object_storage.read", side_effect=read),
            patch("asyncio.sleep", side_effect=sleep),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals.time.monotonic",
                side_effect=lambda: now[0],
            ),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 100),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(TurnPollTimeout) as error:
                await poll_for_turn(fake, skip_lines=0, max_poll_seconds=30, poll_deadline=deadline)
        assert error.value.elapsed == (30 if deadline is None else int(now[0]))

    @pytest.mark.asyncio
    async def test_salvage_reassembles_chunked_message(self):
        # Response split across agent_message_chunk slices, then null-cost usage_update — salvage
        # reparses from start-of-turn and returns all chunks, not just the last.
        log = "\n".join(
            [
                _agent_message_chunk_line("Part-one."),
                _agent_message_chunk_line("Part-two."),
                _agent_message_chunk_line("Part-three."),
                _usage_update_line(165000),
            ]
        )
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "Part-one.Part-two.Part-three."

    @pytest.mark.asyncio
    async def test_does_not_salvage_turn_active_near_deadline(self):
        # New lines (with the fingerprint tail) arrive on every poll right up to the deadline, so
        # silence never clears the floor — the still-active turn must fail, not be salvaged.
        lines: list[str] = []
        logs = []
        for i in range(1, 6):
            lines += [_agent_message_line(f"chunk-{i}"), _usage_update_line()]
            logs.append("\n".join(lines))
        poll_iter = iter(logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter, logs[-1])

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 50),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    async def test_declines_salvage_when_reread_shows_nonterminal_activity(self):
        # The silence floor was crossed, but the salvage reread's tail is a bare agent_message (no
        # end_turn, no null-cost usage_update) — the turn was still producing output, not finalized.
        # The tail, not a line count, is the discriminator: a non-terminal tail must decline and time
        # out rather than truncate a possibly-live turn.
        quiet = [_agent_message_line("close-out summary"), _usage_update_line(165000)]  # fingerprint tail
        grown = [*quiet, _agent_message_line("actually still going")]  # non-terminal tail on the reread
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # Polls 1-3 are steady (quiet); the 4th read is the salvage reread, which ends mid-stream.
            return "\n".join(grown) if calls["n"] > 3 else "\n".join(quiet)

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    async def test_completes_when_end_turn_recovered_on_reread(self):
        # The final polls missed the closing line; the salvage reread sees the real end_turn. The turn
        # completed (late), so it's returned as a normal completion, not declined as "grown" activity.
        quiet = "\n".join([_agent_message_line("final answer")])  # no end_turn yet
        completed = "\n".join([_agent_message_line("final answer"), _end_turn_line()])  # end_turn on reread
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # polls 1-3 miss the closing line; the salvage reread (4th) sees the real end_turn.
            return completed if calls["n"] > 3 else quiet

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "final answer"

    @pytest.mark.asyncio
    async def test_salvages_despite_eventually_consistent_short_final_poll(self):
        # An earlier poll saw the full log; the final polls got a stale, shorter S3 read. The salvage
        # reread recovers the full log and salvages off its fingerprint tail — no line-count comparison
        # is involved, so an eventually-consistent short final read can't cause a false decline.
        full = "\n".join(
            [
                _user_message_line("prompt"),
                _agent_message_line("close-out summary"),
                _usage_update_line(165000),
            ]
        )
        short = "\n".join([_user_message_line("prompt"), _agent_message_line("close-out summary")])
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # poll 1 sees the full 3-line log; polls 2-3 get a stale 2-line read; the salvage reread is full.
            return short if calls["n"] in (2, 3) else full

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"

    @pytest.mark.asyncio
    async def test_salvages_when_finalization_fingerprint_lands_on_reread(self):
        # The agent's final message was seen during polling, but the closing null-cost usage_update
        # only becomes visible on the timeout reread. The completed fingerprint must be salvaged — not
        # declined as "new activity" just because the reread has one more line than the polls saw.
        seen = "\n".join([_agent_message_line("close-out summary")])  # message only, no fingerprint yet
        finalized = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000)])
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # polls 1-3 see only the message; the salvage reread (4th) sees the null-cost usage_update.
            return finalized if calls["n"] > 3 else seen

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"

    @pytest.mark.asyncio
    async def test_declines_salvage_when_reread_shows_new_chunk_after_final_poll(self):
        # A null-cost usage_update is also emitted between chunks of an active turn. If the agent emits
        # another chunk (message + null-cost usage) after the final poll, the reread's tail is still
        # fingerprint-shaped but it grew 2 lines past the high-water mark — fresh activity with no
        # silence window, so it could still be live. Salvaging would truncate it; this declines.
        polled = "\n".join([_agent_message_line("working"), _usage_update_line()])  # fingerprint tail
        active = "\n".join(
            [
                _agent_message_line("working"),
                _usage_update_line(),
                _agent_message_line("still working"),
                _usage_update_line(),
            ]
        )  # a fresh chunk landed; tail is still fingerprint-shaped (+2 lines)
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # polls 1-3 see only "working"; the salvage reread (4th) sees the newly-emitted chunk.
            return active if calls["n"] > 3 else polled

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    async def test_declines_salvage_when_reread_shows_new_tool_activity(self):
        # A tool call is activity that does NOT change the trailing agent_message. If one lands after
        # the final poll followed by a null-cost usage_update, last_message is unchanged and the tail is
        # fingerprint-shaped — but the reread grew 2 lines past the high-water mark, so it's fresh
        # activity with no silence window and must decline (the line count, not the message, catches it).
        polled = "\n".join([_agent_message_line("working"), _usage_update_line()])  # fingerprint tail
        active = "\n".join(
            [_agent_message_line("working"), _usage_update_line(), _tool_call_line("grep"), _usage_update_line()]
        )  # last_message still "working", tail still fingerprint-shaped (+2 lines)
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            return active if calls["n"] > 3 else polled

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    async def test_salvages_chunked_message_streamed_across_polls(self):
        # The final response streams as agent_message_chunks over several polls (each poll's slice holds
        # only the latest chunk), then end_turn is dropped. All chunks landed during polling, so the
        # reread adds nothing past the high-water mark (+0) and the full reassembled message is salvaged.
        c1 = _agent_message_chunk_line("Part-one.")
        full = "\n".join(
            [
                c1,
                _agent_message_chunk_line("Part-two."),
                _agent_message_chunk_line("Part-three."),
                _usage_update_line(165000),
            ]
        )
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # poll 1 sees the first chunk; from poll 2 on the whole chunked message + usage is present.
            return c1 if calls["n"] == 1 else full

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 60),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "Part-one.Part-two.Part-three."

    @pytest.mark.asyncio
    async def test_salvage_propagates_exhausted_storage_error(self):
        # If every salvage reread attempt fails, the storage error propagates (like the poll loop and
        # terminal drain) instead of masquerading as a generic poll timeout.
        quiet = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000)])
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] >= 4:  # polls 1-3 succeed; every salvage reread blips
                raise ObjectStorageError("s3 down")
            return quiet

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(ObjectStorageError):
                await poll_for_turn(fake, skip_lines=0)

    @pytest.mark.asyncio
    async def test_salvage_retries_transient_storage_error(self):
        # A transient S3 error on the salvage read is retried (like the poll loop and terminal drain),
        # so a single blip doesn't fail a turn that is otherwise recoverable.
        quiet = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000)])
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            if calls["n"] == 4:  # the first salvage read blips; the retry (5th) succeeds
                raise ObjectStorageError("transient")
            return quiet

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"

    @pytest.mark.asyncio
    async def test_terminal_status_at_timeout_drains_instead_of_salvaging(self):
        # Fingerprint present but no agent_message, and the run is terminal by the deadline — the
        # timeout path drains (raises the real failure) instead of reporting a bare timeout.
        log = "\n".join([_user_message_line("prompt"), _usage_update_line()])  # fingerprint, no agent_message
        running = FakeTaskRun(status="running")
        failed = FakeTaskRun(status="failed", error_message="sandbox killed")
        statuses = iter([running] * 3 + [failed])

        def next_status(*_args, **_kwargs):
            return next(statuses, failed)

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.models.TaskRun.objects.get", side_effect=next_status),
        ):
            with pytest.raises(RuntimeError, match="terminal status"):
                await poll_for_turn(running, skip_lines=0)

    @pytest.mark.asyncio
    async def test_active_turn_completes_via_end_turn_not_salvage(self):
        # A still-active turn completes via its real end_turn before the budget runs out.
        c1 = [_agent_message_line("working"), _usage_update_line()]
        c2 = [*c1, _agent_message_line("still working"), _usage_update_line()]
        final = [*c2, _agent_message_line("final answer"), _end_turn_line()]
        logs = ["\n".join(c1)] * 3 + ["\n".join(c2)] * 3 + ["\n".join(final)]
        poll_iter = iter(logs)

        def next_log(*_args, **_kwargs):
            return next(poll_iter, "\n".join(final))

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "final answer"
        assert turn.total_lines == len(final)

    @parameterized.expand(
        [
            ("no_usage_update_tail", []),
            ("populated_cost_tail", [_usage_update_line(1000, cost=0.42)]),
            ("cost_key_absent", [_cost_less_usage_update_line()]),
            ("error_after_usage_update", [_usage_update_line(), _agent_error_line("provider 500", "provider_error")]),
        ]
    )
    async def test_does_not_salvage_without_finalization_fingerprint(self, _name, tail_lines):
        # Silence floor cleared, but the tail isn't a null-cost usage_update — so the fingerprint
        # gate (not the floor) blocks salvage and the run times out.
        log = "\n".join([_agent_message_line("intermediate"), *tail_lines])
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @parameterized.expand(
        [
            ("one_console_line", [_console_line("agentsh network events")]),
            (
                "console_then_credential_refresh",
                [_console_line("agentsh network events"), _console_line("Refreshed sandbox credentials: github")],
            ),
            ("sandbox_output", [_console_line("npm install ...", method="_posthog/sandbox_output")]),
        ]
    )
    async def test_salvages_when_late_fingerprint_and_trailing_relay_lines_both_land_on_reread(self, _name, trailing):
        # The growth check must discount transient relay side-channels, not just the tail classifier.
        # Polls saw only the agent_message; the late null-cost usage_update AND trailing relay line(s)
        # both appear on the salvage reread. Raw growth is +2 or more, but only +1 line is turn-relevant
        # (the finalization fingerprint), so salvage must proceed — counting the relay lines as growth
        # would re-open the exact dropped-finalization-behind-trailing-logs case this path recovers.
        seen = _agent_message_line("close-out summary")  # message only, no fingerprint yet
        finalized = "\n".join([_agent_message_line("close-out summary"), _usage_update_line(165000), *trailing])
        calls = {"n": 0}

        def next_log(*_args, **_kwargs):
            calls["n"] += 1
            # polls 1-3 see only the message; the salvage reread (4th) sees the fingerprint + relay lines.
            return finalized if calls["n"] > 3 else seen

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=next_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"

    @pytest.mark.asyncio
    async def test_failed_progress_after_fingerprint_declines_salvage(self):
        # The workflow's failure/cancel handlers emit a `_posthog/progress` status="failed" BEFORE the
        # TaskRun reaches a terminal status. A salvage reread landing in that window must treat the
        # failed progress marker as decisive — not skip it as informational setup progress and report a
        # bogus success off the preceding finalization fingerprint. Status is still non-terminal here,
        # so without this the run would salvage instead of letting the terminal drain win.
        log = "\n".join(
            [_agent_message_line("close-out summary"), _usage_update_line(165000), _progress_line(status="failed")]
        )
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                await poll_for_turn(fake, skip_lines=0)

    @parameterized.expand([("in_progress",), ("completed",)])
    async def test_informational_progress_after_fingerprint_still_salvages(self, status):
        # Only failed/cancelled progress is decisive — an informational progress line (a normal setup
        # step) trailing the fingerprint is still skipped as transient, so the dropped finalization is
        # salvaged as before.
        log = "\n".join(
            [_agent_message_line("close-out summary"), _usage_update_line(165000), _progress_line(status=status)]
        )
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            turn = await poll_for_turn(fake, skip_lines=0)

        assert turn.last_message == "close-out summary"


class TestPollForTurnTimeoutDiagnosis:
    """A wall failure must say which failure it was.

    Every exhausted poll budget raises the same string, so a fleet-wide timeout rate reads as
    one cause when it is really three that need opposite fixes: an agent that never produced a
    turn-relevant line (never got going), one that worked and then went quiet, and one still
    streaming when the budget ran out (the budget is the constraint, not the agent).
    """

    @parameterized.expand(
        [
            ("empty_log", lambda: "", "no_turn_output"),
            # A run whose only output is relay side-channel noise never started a turn either —
            # counting those lines as output would misfile it as a mid-run stall.
            ("side_channel_noise_only", lambda: _console_line("agentsh network events"), "no_turn_output"),
            # The relay echoes the user's prompt into every turn log, so counting it as output
            # would make no_turn_output unreachable — every never-started turn would misfile as a
            # mid-run stall.
            ("prompt_echo_only", lambda: _user_message_line("prompt"), "no_turn_output"),
            ("worked_then_silent", lambda: _agent_message_line("still working"), "stalled_after_output"),
            # Only Pi's "stop" ends a turn normally, so a failed turn must not return its partial text as the answer.
            (
                "pi_turn_ended_with_error",
                lambda: "\n".join([_pi_text_line("partial"), _pi_turn_completed_line("error")]),
                "stalled_after_output",
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_static_log_shape_is_classified(self, _name: str, build_log, expected_stage: str):
        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", return_value=build_log()),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(TurnPollTimeout) as exc_info:
                await poll_for_turn(fake, skip_lines=0)

        assert exc_info.value.stage == expected_stage
        assert exc_info.value.diagnostics()["poll_timeout_stage"] == expected_stage
        # The stage rides in the message too — TaskRun.error_message and Temporal only keep the string.
        assert f"stage={expected_stage}" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_log_still_growing_at_the_wall_is_not_reported_as_a_stall(self):
        # The population that would justify a bigger budget: turn-relevant output right up to the
        # wall. Lumping it in with the dead turns is what makes "is 15 minutes too tight?"
        # unanswerable from the failure data.
        logs = ["\n".join(_agent_message_line(f"step {i}") for i in range(n + 1)) for n in range(4)]
        poll_iter = iter(logs)

        fake = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=lambda *a, **k: next(poll_iter, logs[-1])),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 10),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 30),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.STALE_TURN_SALVAGE_SECONDS", 15),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake),
        ):
            with pytest.raises(TurnPollTimeout) as exc_info:
                await poll_for_turn(fake, skip_lines=0)

        assert exc_info.value.stage == "active_at_budget"
        assert exc_info.value.turn_relevant_lines == 3


class TestPollForTurnPiLog:
    _FIRST_TURN = [_pi_text_line("first answer"), _pi_turn_completed_line()]
    _TOOL_CALL = [
        _pi_event_line({"type": "tool_call_started", "toolCall": {"id": "call-1"}}),
        _pi_event_line({"type": "tool_call_updated", "toolCall": {"id": "call-1", "status": "completed"}}),
    ]

    @staticmethod
    async def _poll(polls: list[list[str]], skip_lines: int = 0) -> TurnPollResult:
        logs = iter("\n".join(lines) for lines in polls)
        fake_task_run = FakeTaskRun()
        with (
            patch("posthog.storage.object_storage.read", side_effect=lambda *_args, **_kwargs: next(logs)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            return await poll_for_turn(fake_task_run, skip_lines=skip_lines)

    @parameterized.expand(
        [
            (
                "keeps_whitespace_between_deltas",
                [[_pi_text_line("two"), _pi_text_line(" words"), _pi_text_line("\n"), _pi_turn_completed_line()]],
                0,
                "two words",
            ),
            (
                "text_spans_polls",
                [
                    [_pi_text_line("start of")],
                    [_pi_text_line("start of"), _pi_text_line(" the answer"), _pi_turn_completed_line()],
                ],
                0,
                "start of the answer",
            ),
            (
                "turn_end_arrives_alone",
                [[_pi_text_line("the answer")], [_pi_text_line("the answer"), _pi_turn_completed_line()]],
                0,
                "the answer",
            ),
            (
                "side_channel_lines_after_turn_end",
                [[_pi_text_line("the answer"), _pi_turn_completed_line(), _console_line("agentsh network events")]],
                0,
                "the answer",
            ),
            (
                "text_before_a_tool_call_is_not_the_answer",
                [[_pi_text_line("checking"), *_TOOL_CALL, _pi_text_line("the answer"), _pi_turn_completed_line()]],
                0,
                "the answer",
            ),
            (
                "compaction_summary_after_the_answer_is_not_the_answer",
                [[_pi_text_line("the answer"), *_pi_compaction_lines("internal summary"), _pi_turn_completed_line()]],
                0,
                "the answer",
            ),
            (
                "compaction_summary_before_the_answer_is_not_part_of_it",
                [
                    [
                        _pi_text_line("earlier text"),
                        *_pi_compaction_lines("internal summary"),
                        _pi_text_line("the answer", timestamp=9),
                        _pi_turn_completed_line(),
                    ]
                ],
                0,
                "the answer",
            ),
            (
                "compaction_without_a_summary_keeps_the_whole_answer",
                [
                    [
                        *_pi_compaction_lines(None),
                        _pi_text_line("the", timestamp=9),
                        _pi_text_line(" answer", timestamp=9),
                        _pi_turn_completed_line(),
                    ]
                ],
                0,
                "the answer",
            ),
            (
                "earlier_turn_is_not_the_answer",
                [
                    [
                        *_FIRST_TURN,
                        _pi_event_line({"type": "user_message"}),
                        _pi_text_line("the answer"),
                        _pi_turn_completed_line(),
                    ]
                ],
                len(_FIRST_TURN),
                "the answer",
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_stop_returns_the_final_message(
        self, _name: str, polls: list[list[str]], skip_lines: int, expected: str
    ):
        turn = await self._poll(polls, skip_lines=skip_lines)

        assert turn.last_message == expected
        assert turn.total_lines == len(polls[-1])

    @parameterized.expand(
        [
            ("after_prompt_echo", [_pi_event_line({"type": "user_message"}), _pi_turn_completed_line()]),
            ("without_prompt_echo", [_pi_turn_completed_line()]),
            ("only_a_compaction_summary", [*_pi_compaction_lines("internal summary"), _pi_turn_completed_line()]),
            (
                "after_tool_call_only",
                [_pi_event_line({"type": "user_message"}), *_TOOL_CALL, _pi_turn_completed_line()],
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_turn_without_text_is_empty_and_does_not_reuse_earlier_text(self, _name: str, turn: list[str]):
        with pytest.raises(EmptyAgentTurnError):
            await self._poll([[*self._FIRST_TURN, *turn]], skip_lines=len(self._FIRST_TURN))


class TestPollForTurnTerminalDrain:
    """Terminal-status drain must recover an agent_message from *this* turn only.

    When the TaskRun reaches a terminal status (FAILED/CANCELLED/COMPLETED) without
    emitting `end_turn`, `_drain_final_log` re-reads the log and walks backward for
    the trailing agent_message. The walk must be bounded by the start-of-turn cursor
    so it never returns a previous turn's response in a multi-turn session.
    """

    @pytest.mark.asyncio
    async def test_terminal_status_does_not_return_previous_turn_message(self):
        """Regression: turn 2 hits terminal status with no agent_message of its own.
        The drain must raise RuntimeError, NOT silently return turn 1's response."""
        turn_1 = [_agent_message_line("turn-1-response"), _end_turn_line()]
        # Turn 2 prompt + tool churn, but the agent died before emitting any agent_message
        # AND before emitting end_turn (so the empty_end_turn path is not what triggers drain).
        turn_2_partial = [_user_message_line("followup question"), _usage_update_line(0)]

        log = "\n".join(turn_1 + turn_2_partial)
        skip = len(turn_1)  # start-of-turn-2 cursor — what MultiTurnSession passes

        # Simulate the task reaching FAILED status mid-poll
        fake_task_run = FakeTaskRun(status="failed", error_message="sandbox killed")

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            with pytest.raises(RuntimeError, match="terminal status"):
                await poll_for_turn(fake_task_run, skip_lines=skip)

    @parameterized.expand(
        [
            ("no_cancel", None),
            ("cancel_without_reason", {}),
            ("cancel_for_other_reason", {"_meta": {"interruptReason": "user_cancelled"}}),
        ]
    )
    @pytest.mark.asyncio
    async def test_terminal_status_recovers_mid_turn_agent_message(
        self, _name: str, cancellation: dict[str, JsonValue] | None
    ) -> None:
        """The original commit's intent must still hold: when the agent emitted an
        agent_message earlier in *this* turn but the workflow then hit terminal status
        without `end_turn`, the drain recovers that message. Verified with skip_lines>0
        so we're sure the scan walks the current-turn slice, not just [0..end)."""
        turn_1 = [_agent_message_line("turn-1-response"), _end_turn_line()]
        # Turn 2: agent emitted text, then died before end_turn (e.g. inactivity timeout)
        turn_2_recoverable = [
            _user_message_line("followup question"),
            _agent_message_line("turn-2-partial-answer"),
            _usage_update_line(0),  # cursor has advanced past the agent_message by now
        ]
        if cancellation is not None:
            turn_2_recoverable.append(
                json.dumps({"notification": {"result": {"stopReason": "cancelled", **cancellation}}})
            )

        log = "\n".join(turn_1 + turn_2_recoverable)
        skip = len(turn_1)
        fake_task_run = FakeTaskRun(status="failed", error_message="sandbox killed")

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=skip)

        assert turn.last_message == "turn-2-partial-answer"

    @pytest.mark.asyncio
    async def test_terminal_status_first_turn_still_scans_full_log(self):
        """First-turn case (skip_lines=0): the drain scans from 0 as before — no behavior
        change for single-turn or initial-turn callers."""
        turn_1 = [
            _user_message_line("initial prompt"),
            _agent_message_line("partial-before-death"),
            _usage_update_line(0),
        ]
        log = "\n".join(turn_1)
        fake_task_run = FakeTaskRun(status="failed", error_message="sandbox killed")

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=0)

        assert turn.last_message == "partial-before-death"

    @pytest.mark.asyncio
    async def test_terminal_status_returns_the_finish_report_over_earlier_commentary(self):
        log = "\n".join(
            [_user_message_line("initial prompt"), _agent_message_line("Checking the repo"), _usage_update_line(0)]
        )
        fake_task_run = FakeTaskRun(status="completed", finish_report='{"title": "Weekly report"}')

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            turn = await poll_for_turn(fake_task_run, skip_lines=0)

        assert turn.last_message == '{"title": "Weekly report"}'


class TestExtractAgentError:
    @parameterized.expand(
        [
            ("upstream_provider_failure", "API Error: 429 rate_limit_error"),
            ("upstream_rate_limited", "Rate limit reached"),
            ("upstream_connection_error", "API Error: Connection error"),
            ("upstream_stream_terminated", "API Error: terminated"),
            ("agent_error", "Something broke inside the agent"),
        ]
    )
    def test_extracts_category_and_message(self, category, message):
        log = "\n".join([_user_message_line("prompt"), _agent_error_line(message, category=category)])
        result = _extract_agent_error(log)
        assert result == AgentError(message=message, category=category)
        assert result.describe() == f"{category}: {message}"

    def test_extracts_message_without_category(self):
        message = "API Error: 429 rate_limit_error"
        result = _extract_agent_error(_agent_error_line(message))
        assert result == AgentError(message=message, category=None)
        assert result.describe() == message

    def test_extracts_legacy_snake_case_category(self):
        message = "API Error: Connection error"
        log = _agent_error_line(message, category="upstream_connection_error").replace(
            '"errorCategory":', '"error_category":'
        )

        result = _extract_agent_error(log)

        assert result == AgentError(message=message, category="upstream_connection_error")

    def test_returns_none_when_no_error_line(self):
        log = "\n".join([_agent_message_line("hello"), _end_turn_line()])
        assert _extract_agent_error(log) is None

    def test_returns_none_for_empty_log(self):
        assert _extract_agent_error(None) is None
        assert _extract_agent_error("") is None

    def test_ignores_error_lines_before_skip_cursor(self):
        # The previous turn's error must not leak into the current turn's drain.
        turn_1 = [_agent_error_line("old failure", category="agent_error")]
        turn_2 = [
            _user_message_line("retry"),
            _agent_error_line("API Error: 429 rate_limit_error", category="upstream_provider_failure"),
        ]
        log = "\n".join(turn_1 + turn_2)
        result = _extract_agent_error(log, skip_lines=len(turn_1))
        assert result == AgentError(message="API Error: 429 rate_limit_error", category="upstream_provider_failure")

    def test_returns_last_error_when_multiple(self):
        log = "\n".join(
            [
                _agent_error_line("first", category="upstream_connection_error"),
                _agent_error_line("API Error: 429 rate_limit_error", category="upstream_provider_failure"),
            ]
        )
        result = _extract_agent_error(log)
        assert result == AgentError(message="API Error: 429 rate_limit_error", category="upstream_provider_failure")


class TestPollForTurnSurfacesAgentError:
    """On a FAILED terminal status, the drain must surface the agent's classified error
    (category + raw message) on TaskRun.error_message, on the raised exception's message that
    Temporal records — never the opaque 'Activity task failed' wrapper — and as typed fields on
    the exception, so a caller separates a retryable provider outage from a scout defect without
    matching the message text."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reason,retryability,error_type,transient",
        [
            ("proxy_invalid", "requires_action", "SandboxExecutionError", False),
            (None, "unknown", "SandboxExecutionError", True),
            (None, "unknown", None, False),
            ("session_held_by_background", "transient", None, True),
        ],
    )
    async def test_startup_failure_survives_without_session_logs(self, reason, retryability, error_type, transient):
        fake_task_run = FakeTaskRun(
            status="failed",
            state={
                "failure_error_type": error_type,
                "startup_failure": {
                    "provider": "claude",
                    "phase": "sdk_initialization",
                    "reason": reason,
                    "retryability": retryability,
                },
            },
        )
        with (
            patch("posthog.storage.object_storage.read", return_value=None),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
        ):
            with pytest.raises(AgentStartupFailed) as error:
                await poll_for_turn(fake_task_run, skip_lines=0)

        assert error.value.failure.reason == reason
        assert error.value.failure.retryability == retryability
        assert error.value.task_id == fake_task_run.task_id
        assert error.value.run_id == fake_task_run.id
        assert isinstance(error.value, SandboxRunFailed)
        assert error.value.error_type == error_type
        assert error.value.transient is transient

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["RepositoryAccessError", "RepositoryCloneError", "GitHubAuthenticationError"])
    async def test_repository_failure_survives_the_task_boundary(self, failure):
        run = FakeTaskRun(status="failed", error_message="Activity task failed", state={"failure_error_type": failure})
        with (
            patch("posthog.storage.object_storage.read", return_value=""),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=run),
        ):
            with pytest.raises(RepositoryContextUnavailable, match=failure):
                await poll_for_turn(run)

    @parameterized.expand(
        [
            ("upstream_provider_failure", "API Error: 429 rate_limit_error", True),
            ("upstream_rate_limited", "Rate limit reached", True),
            ("upstream_connection_error", "API Error: Connection error", True),
            ("upstream_stream_terminated", "API Error: terminated", True),
            ("upstream_timeout", "API Error: Request timed out", True),
            ("task_spend_limit", "This agent run reached its spend limit", False),
            ("agent_error", "Unhandled exception in agent loop", False),
        ]
    )
    @pytest.mark.asyncio
    async def test_surfaces_classified_error(self, category, message, retryable_upstream):
        turn_1 = [_agent_message_line("turn-1-response"), _end_turn_line()]
        # Turn 2 died with a classified error and no agent_message / end_turn.
        turn_2 = [_user_message_line("followup"), _usage_update_line(0), _agent_error_line(message, category=category)]
        log = "\n".join(turn_1 + turn_2)
        skip = len(turn_1)
        # The workflow recorded the generic Temporal wrapper — the drain must override it.
        fake_task_run = FakeTaskRun(status="failed", error_message="Activity task failed")

        persist = AsyncMock()
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._persist_task_run_error_message",
                new=persist,
            ),
        ):
            with pytest.raises(AgentTurnFailed) as exc_info:
                await poll_for_turn(fake_task_run, skip_lines=skip)

        expected = f"{category}: {message}"
        # Temporal activity failure carries the classified error, not "Activity task failed".
        assert expected in str(exc_info.value)
        assert "Activity task failed" not in str(exc_info.value)
        # The same classified error is persisted onto TaskRun.error_message.
        persist.assert_awaited_once_with(str(fake_task_run.id), expected)
        assert exc_info.value.category == category
        assert exc_info.value.agent_message == message
        assert exc_info.value.retryable_upstream is retryable_upstream

    @pytest.mark.asyncio
    async def test_acceptance_provider_failure_429(self):
        turn = [
            _user_message_line("summarize"),
            _agent_error_line("API Error: 429 rate_limit_error", category="upstream_provider_failure"),
        ]
        fake_task_run = FakeTaskRun(status="failed", error_message="Activity task failed")

        persist = AsyncMock()
        with (
            patch("posthog.storage.object_storage.read", return_value="\n".join(turn)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._persist_task_run_error_message",
                new=persist,
            ),
        ):
            with pytest.raises(RuntimeError) as exc_info:
                await poll_for_turn(fake_task_run, skip_lines=0)

        # The value persisted to TaskRun.error_message carries the category + 429 text.
        expected = "upstream_provider_failure: API Error: 429 rate_limit_error"
        persist.assert_awaited_once_with(str(fake_task_run.id), expected)
        assert "upstream_provider_failure" in str(exc_info.value)
        assert "429 rate_limit_error" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_error_without_category_falls_back_to_message(self):
        # Older agent build: no error_category, but the raw message still beats the wrapper.
        turn = [_user_message_line("summarize"), _agent_error_line("API Error: 429 rate_limit_error")]
        fake_task_run = FakeTaskRun(status="failed", error_message="Activity task failed")

        persist = AsyncMock()
        with (
            patch("posthog.storage.object_storage.read", return_value="\n".join(turn)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._persist_task_run_error_message",
                new=persist,
            ),
        ):
            with pytest.raises(AgentTurnFailed) as exc_info:
                await poll_for_turn(fake_task_run, skip_lines=0)

        # No category prefix — the raw message is persisted and surfaced.
        persist.assert_awaited_once_with(str(fake_task_run.id), "API Error: 429 rate_limit_error")
        assert "API Error: 429 rate_limit_error" in str(exc_info.value)
        assert exc_info.value.category is None
        assert exc_info.value.retryable_upstream is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "state,expected_error_type,expected_transient",
        [
            (None, None, False),
            ({"startup_failure": {"reason": "proxy_invalid", "retryability": "requires_action"}}, None, False),
            ({"failure_error_type": "RepositoryCloneError"}, "RepositoryCloneError", True),
            ({"failure_error_type": "RepositoryAccessError"}, "RepositoryAccessError", False),
        ],
    )
    async def test_missing_structured_error_keeps_generic_behavior(
        self, state, expected_error_type, expected_transient
    ):
        # No _posthog/error line: the drain must keep today's generic message and
        # must not touch TaskRun.error_message.
        turn = [_user_message_line("summarize"), _usage_update_line(0)]
        fake_task_run = FakeTaskRun(status="failed", error_message="Activity task failed", state=state)

        persist = AsyncMock()
        with (
            patch("posthog.storage.object_storage.read", return_value="\n".join(turn)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._persist_task_run_error_message",
                new=persist,
            ),
        ):
            with pytest.raises(RuntimeError, match="no agent message") as exc_info:
                await poll_for_turn(fake_task_run, skip_lines=0)

        assert "Activity task failed" in str(exc_info.value)
        # No agent classification to carry, so the generic failure stays untyped.
        assert not isinstance(exc_info.value, AgentTurnFailed)
        assert isinstance(exc_info.value, SandboxRunFailed)
        assert exc_info.value.error_type == expected_error_type
        assert exc_info.value.transient is expected_transient
        persist.assert_not_awaited()
        assert fake_task_run.error_message == "Activity task failed"

    @pytest.mark.asyncio
    async def test_cancelled_status_does_not_surface_agent_error(self):
        # CANCELLED is a user action — even with an agent error present, keep generic behavior.
        turn = [
            _user_message_line("summarize"),
            _agent_error_line("API Error: terminated", category="upstream_stream_terminated"),
        ]
        fake_task_run = FakeTaskRun(status="cancelled", error_message="cancelled by user")

        persist = AsyncMock()
        with (
            patch("posthog.storage.object_storage.read", return_value="\n".join(turn)),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=fake_task_run),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_internals._persist_task_run_error_message",
                new=persist,
            ),
        ):
            with pytest.raises(RuntimeError, match="no agent message"):
                await poll_for_turn(fake_task_run, skip_lines=0)

        persist.assert_not_awaited()


class TestMultiTurnSessionRetry:
    """send_followup must retry once on EmptyAgentTurnError and propagate if the retry
    also fails, so upstream sees a typed failure rather than a timeout or parse error."""

    def _make_session(self) -> MultiTurnSession:
        # Bypass MultiTurnSession.start (which creates a real Task) by building the
        # dataclass directly — the retry logic only needs task_run + workflow_handle.
        workflow_handle = AsyncMock()
        workflow_handle.signal = AsyncMock()
        session = MultiTurnSession(
            task=object(),  # type: ignore[arg-type]
            task_run=FakeTaskRun(),  # type: ignore[arg-type]
            _workflow_handle=workflow_handle,
        )
        return session

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "first_reply",
        ["private-reply-text", '{"value":', '{"value": "private-value"}'],
    )
    @pytest.mark.parametrize(
        "retry_reply,max_json_retries,invalid_corrections",
        [
            (None, 1, 0),
            ('{"value": "ok"}', 1, 0),
            ('{"value": "still-invalid"}', 1, 0),
            ('{"value": "ok"}', 4, 3),
            ('{"value": "still-invalid"}', 4, 3),
        ],
    )
    async def test_json_retry_preserves_schema_and_context(
        self,
        first_reply: str,
        retry_reply: str | None,
        max_json_retries: int,
        invalid_corrections: int,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        session = self._make_session()
        replies = [first_reply] + ['{"value": "private-value"}'] * invalid_corrections
        if retry_reply is not None:
            replies.append(retry_reply)
        poll = AsyncMock(
            side_effect=[
                TurnPollResult(last_message=reply, full_log=None, total_lines=index * 10, printed_lines=index * 5)
                for index, reply in enumerate(replies, start=1)
            ]
        )
        with (
            caplog.at_level(logging.WARNING),
            patch("products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn", new=poll),
        ):
            validation_context: dict[str, object] = {"expected_value": "ok"}
            if retry_reply == '{"value": "ok"}':
                result = await session.send_followup(
                    "question",
                    _ContextResp,
                    json_retry_prompt="Return valid JSON",
                    max_json_retries=max_json_retries,
                    validation_context=validation_context,
                    output_schema=_ContextResp.model_json_schema(),
                )
                assert result.value == "ok"
            else:
                with pytest.raises(ValueError):
                    await session.send_followup(
                        "question",
                        _ContextResp,
                        json_retry_prompt="Return valid JSON" if retry_reply is not None else None,
                        max_json_retries=max_json_retries,
                        validation_context=validation_context,
                        output_schema=_ContextResp.model_json_schema(),
                    )

        assert poll.await_count == len(replies)
        if retry_reply is not None:
            assert poll.await_args_list[1].kwargs["skip_lines"] == 10
            retry_prompt = cast(AsyncMock, session._workflow_handle).signal.await_args_list[-1].args[1]
            assert retry_prompt.startswith("Return valid JSON")
            if first_reply == '{"value": "private-value"}' or invalid_corrections:
                assert '"type": "value_error"' in retry_prompt
                assert "private-value" not in retry_prompt
            assert json.loads(retry_prompt.split("matches this schema:\n")[1]) == _ContextResp.model_json_schema()
            assert "asking for corrected JSON" in caplog.text
        assert "private-reply-text" not in caplog.text
        assert "private-value" not in caplog.text

    @pytest.mark.asyncio
    async def test_json_retry_does_not_echo_untrusted_validation_locations(self) -> None:
        session = self._make_session()
        replies = [
            json.dumps({"values": {"untrusted-instruction-key": "private-rejected-value"}}),
            json.dumps({"values": {"answer": 42}}),
        ]
        poll = AsyncMock(
            side_effect=[
                TurnPollResult(last_message=reply, full_log=None, total_lines=index, printed_lines=index)
                for index, reply in enumerate(replies, start=1)
            ]
        )
        with patch("products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn", new=poll):
            result = await session.send_followup("question", _MappingResp, json_retry_prompt="Return valid JSON")

        assert result.values == {"answer": 42}
        retry_prompt = cast(AsyncMock, session._workflow_handle).signal.await_args.args[1]
        assert "untrusted-instruction-key" not in retry_prompt
        assert "private-rejected-value" not in retry_prompt
        assert '"loc": ["values"]' in retry_prompt

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial", [False, True])
    @pytest.mark.parametrize("include_schema", [False, True])
    async def test_corrections_preserve_the_callers_output_schema(self, initial: bool, include_schema: bool) -> None:
        session = self._make_session()
        schema = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}
        followup = AsyncMock(return_value='{"value": "ok"}')
        with (
            patch.object(MultiTurnSession, "start_raw", AsyncMock(return_value=(session, "prose"))),
            patch.object(MultiTurnSession, "send_followup_raw", followup),
        ):
            if initial:
                _, result = await MultiTurnSession.start(
                    "question",
                    MagicMock(),
                    _InternalResp,
                    profile=USER,
                    json_retry_prompt="Return JSON",
                    output_schema=schema if include_schema else None,
                )
            else:
                followup.side_effect = ["prose", '{"value": "ok"}']
                result = await session.send_followup(
                    "question",
                    _InternalResp,
                    json_retry_prompt="Return JSON",
                    output_schema=schema if include_schema else None,
                )
        assert result.value == "ok"
        assert followup.await_args is not None
        correction = followup.await_args.args[0]
        assert "internal_value" not in correction
        if include_schema:
            assert json.loads(correction.split("matches this schema:\n")[1]) == schema
        else:
            assert "matches this schema:" not in correction

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial", [False, True])
    async def test_decoder_recursion_failure_uses_the_correction_budget(self, initial: bool) -> None:
        session = self._make_session()
        rejected = '{"value": "unparsed"}'
        decode = json.JSONDecoder.raw_decode

        def decode_with_limit(decoder: json.JSONDecoder, text: str, idx: int = 0) -> tuple[object, int]:
            if text == rejected:
                raise RecursionError("private rejected content")
            return decode(decoder, text, idx)

        followup = AsyncMock(side_effect=['{"value": "ok"}'] if initial else [rejected, '{"value": "ok"}'])
        with (
            patch("json.JSONDecoder.raw_decode", autospec=True, side_effect=decode_with_limit),
            patch.object(MultiTurnSession, "start_raw", AsyncMock(return_value=(session, rejected))),
            patch.object(MultiTurnSession, "send_followup_raw", followup),
        ):
            if initial:
                _, result = await MultiTurnSession.start(
                    "question", MagicMock(), _Resp, profile=USER, json_retry_prompt="Return JSON"
                )
            else:
                result = await session.send_followup("question", _Resp, json_retry_prompt="Return JSON")
        assert result.value == "ok"
        assert followup.await_args is not None
        assert "private rejected content" not in followup.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("initial", [False, True])
    async def test_terminal_validation_failure_contains_only_safe_diagnostics(self, initial: bool) -> None:
        session = self._make_session()
        rejected = '{"value": {"private-rejected-key": "private-rejected-value"}}'
        end = AsyncMock()
        with (
            patch.object(MultiTurnSession, "end", end),
            patch.object(MultiTurnSession, "start_raw", AsyncMock(return_value=(session, rejected))),
            patch.object(MultiTurnSession, "send_followup_raw", AsyncMock(return_value=rejected)),
            pytest.raises(AgentOutputValidationError) as raised,
        ):
            if initial:
                await MultiTurnSession.start(
                    "question", MagicMock(), _Resp, profile=USER, json_retry_prompt="Return JSON"
                )
            else:
                await session.send_followup("question", _Resp, json_retry_prompt="Return JSON")
        assert raised.value.__context__ is None
        assert raised.value.__cause__ is None
        assert "private-rejected" not in str(raised.value)
        assert '"type": "string_type"' in str(raised.value)
        if initial:
            assert end.await_args is not None
            assert "private-rejected" not in end.await_args.kwargs["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("during_retry", [False, True])
    @pytest.mark.parametrize(
        "failure", [RuntimeError("poll failed"), ValueError("poll failed"), asyncio.CancelledError()]
    )
    async def test_json_retry_propagates_execution_failures(self, during_retry: bool, failure: BaseException) -> None:
        session = self._make_session()
        responses = (
            [TurnPollResult(last_message="prose", full_log=None, total_lines=10, printed_lines=5), failure]
            if during_retry
            else [failure]
        )
        poll = AsyncMock(side_effect=responses)
        with patch("products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn", new=poll):
            with pytest.raises(type(failure)) as raised:
                await session.send_followup(
                    "question",
                    _Resp,
                    json_retry_prompt="Return valid JSON",
                    fallback_from_text=lambda text: _Resp(value=text),
                )

        assert raised.value is failure
        assert poll.await_count == len(responses)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("deadline,turns", [(None, 1), (float("inf"), 2), (0.0, 1)])
    @pytest.mark.parametrize("json_retry_prompt", [None, "Return valid JSON"])
    async def test_happy_path_no_retry(self, deadline: float | None, turns: int, json_retry_prompt: str | None) -> None:
        session = self._make_session()
        session.poll_deadline = deadline
        agent_response = json.dumps({"value": "ok"})

        with patch(
            "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
            new=AsyncMock(
                return_value=TurnPollResult(last_message=agent_response, full_log=None, total_lines=10, printed_lines=5)
            ),
        ) as poll:
            if deadline == 0.0:
                with pytest.raises(TimeoutError):
                    await session.send_followup("hello", _Resp, label="unit", json_retry_prompt=json_retry_prompt)
                cast(AsyncMock, session._workflow_handle).signal.assert_not_awaited()
                poll.assert_not_awaited()
                return
            for _ in range(turns):
                result = await session.send_followup("hello", _Resp, label="unit", json_retry_prompt=json_retry_prompt)
                assert result == _Resp(value="ok")

        assert all(call.kwargs["poll_deadline"] == deadline for call in poll.await_args_list)
        assert session._workflow_handle.signal.await_count == turns  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_retries_once_on_empty_end_turn(self):
        session = self._make_session()
        agent_response = json.dumps({"value": "retry-success"})

        poll_mock = AsyncMock(
            side_effect=[
                EmptyAgentTurnError("empty", total_lines=12, printed_lines=7),
                TurnPollResult(last_message=agent_response, full_log=None, total_lines=20, printed_lines=10),
            ]
        )
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
            new=poll_mock,
        ):
            result = await session.send_followup("please prioritize", _Resp, label="priority")

        assert result == _Resp(value="retry-success")
        # Signal sent twice: original + retry with nudge suffix
        assert session._workflow_handle.signal.await_count == 2  # type: ignore[union-attr]
        retry_call = session._workflow_handle.signal.await_args_list[1]  # type: ignore[union-attr]
        retry_message = retry_call.args[1]
        assert retry_message == "please prioritize" + _EMPTY_TURN_RETRY_NUDGE
        # Offsets must advance past the empty-turn lines so the retry polls from the tail
        assert session.log_lines_seen == 20
        assert session.printed_lines == 10

    @pytest.mark.asyncio
    async def test_raises_after_two_consecutive_empty_turns(self):
        session = self._make_session()

        poll_mock = AsyncMock(
            side_effect=[
                EmptyAgentTurnError("empty-1", total_lines=12, printed_lines=7),
                EmptyAgentTurnError("empty-2", total_lines=15, printed_lines=8),
            ]
        )
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
            new=poll_mock,
        ):
            with pytest.raises(EmptyAgentTurnError, match="twice"):
                await session.send_followup("x", _Resp, label="priority")

        # Still signaled twice — we *tried* to retry before giving up
        assert session._workflow_handle.signal.await_count == 2  # type: ignore[union-attr]

    @pytest.mark.asyncio
    async def test_full_retry_path_with_real_poll_loop(self):
        """End-to-end integration: send_followup → real poll_for_turn → real _check_logs
        → EmptyAgentTurnError → retry → real _check_logs finds agent_message → parsed.

        The log fixture mirrors the production incident: initial turn with a real
        agent_message, then an empty turn (usage_update + end_turn, no agent_message),
        then a recovered turn on retry. Log visibility grows as send_followup_message
        signals arrive — simulating how the sandbox appends lines after each prompt.
        """
        fixture_lines = (FIXTURES_DIR / "agent_log_empty_end_turn_retry.jsonl").read_text().strip().split("\n")
        assert len(fixture_lines) == 8  # sanity: fixture hasn't drifted

        # Log state evolves with each followup signal. Heartbeat signals (1 positional
        # arg) don't advance; send_followup_message signals (2 positional args) do.
        followup_signals = {"count": 0}

        async def record_signal(*args, **kwargs):
            if len(args) >= 2:
                followup_signals["count"] += 1

        def current_log(*_args, **_kwargs):
            n = followup_signals["count"]
            if n == 0:
                visible = 2  # only the prior completed turn
            elif n == 1:
                visible = 5  # empty turn appended (user_message_chunk + usage_update + end_turn)
            else:
                visible = 8  # recovered turn appended (user_message_chunk + agent_message + end_turn)
            return "\n".join(fixture_lines[:visible])

        session = self._make_session()
        session._workflow_handle.signal = AsyncMock(side_effect=record_signal)  # type: ignore[union-attr,method-assign]  # ty: ignore[invalid-assignment]
        # Session state as if MultiTurnSession.start already consumed the initial turn.
        session.log_lines_seen = 2
        session.printed_lines = 2

        with (
            patch("posthog.storage.object_storage.read", side_effect=current_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=FakeTaskRun()),
        ):
            result = await session.send_followup("please respond", _Resp, label="priority")

        assert result == _Resp(value="recovered-after-retry")
        # Two followup signals: the original + the retry with nudge suffix.
        assert followup_signals["count"] == 2
        signal_calls = session._workflow_handle.signal.await_args_list  # type: ignore[union-attr]
        followup_calls = [c for c in signal_calls if len(c.args) >= 2]
        assert followup_calls[0].args[1] == "please respond"
        assert followup_calls[1].args[1] == "please respond" + _EMPTY_TURN_RETRY_NUDGE
        # Offsets advanced past the recovered turn.
        assert session.log_lines_seen == 8

    @parameterized.expand(
        [
            ("budget_without_partial_text", _BUDGET_STOP_LINE, "task_spend_limit", False, False),
            ("budget_with_partial_text", _BUDGET_STOP_LINE, "task_spend_limit", True, False),
            ("budget_first_visible_in_terminal_drain", _BUDGET_STOP_LINE, "task_spend_limit", True, True),
            ("refusal_without_partial_text", _REJECTED_REFUSAL_LINE, "upstream_request_rejected", False, False),
            ("refusal_with_partial_text", _REJECTED_REFUSAL_LINE, "upstream_request_rejected", True, False),
            (
                "refusal_first_visible_in_terminal_drain",
                _REJECTED_REFUSAL_LINE,
                "upstream_request_rejected",
                True,
                True,
            ),
        ]
    )
    @pytest.mark.asyncio
    async def test_terminal_stop_fails_without_retrying_or_returning_partial_text(
        self, _name: str, stop_line: str, category: str, partial_text: bool, stop_visible_in_drain: bool
    ) -> None:
        previous_turn = [_agent_message_line("previous response"), _end_turn_line()]
        current_turn = [_user_message_line("followup question")]
        if partial_text:
            current_turn.append(_agent_message_line("unfinished response"))
        stopped_log = "\n".join([*previous_turn, *current_turn, stop_line])
        visible_logs = iter(["\n".join(previous_turn + current_turn)] if stop_visible_in_drain else [])

        def read_log(*_args: object, **_kwargs: object) -> str:
            return next(visible_logs, stopped_log)

        session = self._make_session()
        session.log_lines_seen = len(previous_turn)
        session.printed_lines = len(previous_turn)
        with (
            patch("posthog.storage.object_storage.read", side_effect=read_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 1),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.MAX_POLL_SECONDS", 1),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=FakeTaskRun(status="failed")),
        ):
            with pytest.raises(AgentTurnFailed) as exc_info:
                await session.send_followup_raw("followup question")

        assert exc_info.value.category == category
        assert exc_info.value.retryable_upstream is False
        assert isinstance(session._workflow_handle, AsyncMock)
        followup_calls = [call for call in session._workflow_handle.signal.await_args_list if len(call.args) >= 2]
        assert len(followup_calls) == 1
        assert followup_calls[0].args[1] == "followup question"

    async def _send_followups_over_growing_log(
        self, turns: list[list[str]], messages: list[str]
    ) -> tuple[MultiTurnSession, list[str], list[str | BaseException]]:
        previous_turn = [_agent_message_line("previous response"), _end_turn_line()]
        sent: list[str] = []
        reads = {"since_signal": 0}

        async def record_signal(*args: object, **_kwargs: object) -> None:
            if len(args) >= 2:
                sent.append(cast(str, args[1]))
                reads["since_signal"] = 0

        def current_log(*_args: object, **_kwargs: object) -> str:
            reads["since_signal"] += 1
            done = [line for turn in turns[: len(sent) - 1] for line in turn]
            latest = turns[len(sent) - 1] if sent else []
            visible = latest[:1] if reads["since_signal"] == 1 else latest
            return "\n".join(previous_turn + done + visible)

        session = self._make_session()
        session._workflow_handle.signal = AsyncMock(side_effect=record_signal)  # type: ignore[union-attr,method-assign]  # ty: ignore[invalid-assignment]
        session.log_lines_seen = len(previous_turn)
        session.printed_lines = len(previous_turn)
        outcomes: list[str | BaseException] = []
        with (
            patch("posthog.storage.object_storage.read", side_effect=current_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.models.TaskRun.objects.get", return_value=FakeTaskRun()),
        ):
            for message in messages:
                try:
                    outcomes.append(await session.send_followup_raw(message))
                except (AgentTurnFailed, EmptyAgentTurnError) as error:
                    outcomes.append(error)
        return session, sent, outcomes

    @pytest.mark.asyncio
    async def test_unmarked_refusal_keeps_the_nudge_retry(self) -> None:
        _session, sent, outcomes = await self._send_followups_over_growing_log(
            [
                [_user_message_line("question"), _refusal_line()],
                [_user_message_line("question"), _agent_message_line("answer"), _end_turn_line()],
            ],
            ["question"],
        )

        assert sent == ["question", "question" + _EMPTY_TURN_RETRY_NUDGE]
        assert outcomes == ["answer"]

    @pytest.mark.asyncio
    async def test_rejected_refusal_leaves_the_session_usable_for_the_next_turn(self) -> None:
        _session, sent, outcomes = await self._send_followups_over_growing_log(
            [
                [_user_message_line("first"), _REJECTED_REFUSAL_LINE],
                [_user_message_line("second"), _agent_message_line("second answer"), _end_turn_line()],
            ],
            ["first", "second"],
        )

        assert sent == ["first", "second"]
        assert isinstance(outcomes[0], AgentTurnFailed)
        assert outcomes[0].category == "upstream_request_rejected"
        assert outcomes[1] == "second answer"

    @parameterized.expand(
        [
            ("refused_last", [], "failed", {"run-1": "upstream_request_rejected"}),
            ("refused_last_but_ended_completed", [], "completed", {}),
            (
                "recovered_after_the_refusal",
                [_agent_message_line("second answer"), _end_turn_line()],
                "failed",
                {},
            ),
            ("failed_differently_after_the_refusal", [_BUDGET_STOP_LINE], "failed", {}),
        ]
    )
    @pytest.mark.asyncio
    async def test_failed_end_records_the_category_of_a_refused_last_turn(
        self, _name: str, second_turn: list[str], status: str, expected: dict[str, str]
    ) -> None:
        turns = [[_user_message_line("first"), _REJECTED_REFUSAL_LINE]]
        if second_turn:
            turns.append([_user_message_line("second"), *second_turn])
        session, _sent, _outcomes = await self._send_followups_over_growing_log(
            turns, ["first", "second"][: len(turns)]
        )
        recorded: dict[str, str] = {}
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.record_run_failure_cause",
            side_effect=lambda run_id, error_type: recorded.update({run_id: error_type}),
        ):
            await session.end(status=status, error="caller gave up")

        assert recorded == expected

    @pytest.mark.asyncio
    async def test_advances_offsets_from_error_before_retrying(self):
        """Regression: the retry must poll from the updated tail. Otherwise it would
        re-see the previous turn's end_turn and think that's still the current turn."""
        session = self._make_session()
        session.log_lines_seen = 5
        session.printed_lines = 3
        agent_response = json.dumps({"value": "ok"})

        captured_skip_lines: list[int] = []

        async def fake_poll(task_run, *, skip_lines=0, printed_lines=0, **kwargs):
            captured_skip_lines.append(skip_lines)
            if len(captured_skip_lines) == 1:
                raise EmptyAgentTurnError("empty", total_lines=99, printed_lines=50)
            return TurnPollResult(last_message=agent_response, full_log=None, total_lines=120, printed_lines=60)

        with patch(
            "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
            new=fake_poll,
        ):
            await session.send_followup("x", _Resp, label="priority")

        assert captured_skip_lines == [5, 99]


@pytest.mark.django_db(transaction=True)
class TestMultiTurnSessionStartBranch:
    """Regression: an earlier impl rewrote branch='master' to None as a sentinel for
    'use repo default'. That sentinel was removed once callers stopped defaulting to
    'master'. The branch arg must now reach TaskRun.branch unchanged so repos with
    non-master defaults aren't forced into a failing checkout."""

    @staticmethod
    def _setup_team_and_user() -> tuple[Team, User]:
        org = Organization.objects.create(name="Test Org")
        team = Team.objects.create(organization=org, name="Test Team")
        user = User.objects.create(email="branch-test@example.com")
        Integration.objects.create(team=team, kind="github", config={})
        return team, user

    @pytest.mark.asyncio
    @pytest.mark.parametrize("branch", [None, "master", "main", "feature/x"])
    async def test_branch_passed_through_to_task_run(self, branch):
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id, repository="posthog/posthog")
        agent_response = json.dumps({"value": "ok"})

        with (
            patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.async_connect",
                new=AsyncMock(return_value=MagicMock(get_workflow_handle=MagicMock(return_value=AsyncMock()))),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
                new=AsyncMock(
                    return_value=TurnPollResult(
                        last_message=agent_response, full_log=None, total_lines=1, printed_lines=1
                    )
                ),
            ),
        ):
            kwargs = {"branch": branch} if branch is not None else {}
            session, _ = await MultiTurnSession.start(
                prompt="hello",
                context=context,
                model=_Resp,
                profile=USER,
                **kwargs,
            )

        # Re-fetch from DB to confirm the value was actually persisted, not just
        # held in memory by the in-process Task object.
        persisted = await sync_to_async(TaskRun.objects.get)(id=session.task_run.id)
        assert persisted.branch == branch


class TestMultiTurnSessionStartCleanup:
    """Regression: if MultiTurnSession.start raises after create_task_and_trigger
    has already started the workflow (e.g. poll_for_turn fails), the failure path
    must signal completion so the orphaned workflow doesn't run until its
    inactivity timeout."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "poll_error,expected_failure_error_type",
        [
            (RuntimeError("storage explode"), None),
            (
                TurnPollTimeout(
                    "storage explode", stage="silent", elapsed=1, stale_seconds=1, total_lines=0, turn_relevant_lines=0
                ),
                "poll_timeout",
            ),
        ],
    )
    async def test_cleans_up_when_initial_poll_fails(self, poll_error, expected_failure_error_type):
        fake_task = MagicMock()
        fake_task.id = "task-id"
        fake_run = MagicMock()
        fake_run.id = "run-id"

        mock_handle = MagicMock()
        mock_handle.signal = AsyncMock()
        mock_client = MagicMock(get_workflow_handle=MagicMock(return_value=mock_handle))

        with (
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.create_task_and_trigger",
                new=AsyncMock(return_value=(fake_task, fake_run)),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.async_connect",
                new=AsyncMock(return_value=mock_client),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.poll_for_turn",
                new=AsyncMock(side_effect=poll_error),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.record_run_failure_cause"
            ) as record_cause,
            pytest.raises(RuntimeError, match="storage explode"),
        ):
            await MultiTurnSession.start(
                prompt="test",
                context=CustomPromptSandboxContext(team_id=1, user_id=2),
                model=_Resp,
                profile=USER,
            )

        # session.end() must have signalled the workflow exactly once on the cleanup path.
        mock_handle.signal.assert_called_once()
        assert mock_handle.signal.call_args.kwargs["args"] == ["failed", "storage explode"]
        if expected_failure_error_type is None:
            record_cause.assert_not_called()
        else:
            record_cause.assert_called_once_with("run-id", expected_failure_error_type)

    @pytest.mark.asyncio
    async def test_refused_first_turn_ends_the_run_as_a_rejected_request(self) -> None:
        mock_handle = MagicMock()
        mock_handle.signal = AsyncMock()
        refused_log = "\n".join([_agent_message_line("partial answer"), _REJECTED_REFUSAL_LINE])

        with (
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.create_task_and_trigger",
                new=AsyncMock(return_value=(MagicMock(id="task-1"), FakeTaskRun())),
            ),
            patch(
                "products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.async_connect",
                new=AsyncMock(return_value=MagicMock(get_workflow_handle=MagicMock(return_value=mock_handle))),
            ),
            patch("posthog.storage.object_storage.read", return_value=refused_log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_multi_turn_runner.record_run_failure_cause"),
            pytest.raises(AgentTurnFailed) as exc_info,
        ):
            await MultiTurnSession.start(
                prompt="test",
                context=CustomPromptSandboxContext(team_id=1, user_id=2),
                model=_Resp,
                profile=USER,
            )

        assert turn_failure_error_type(exc_info.value) == "upstream_request_rejected"


@pytest.mark.django_db(transaction=True)
class TestCreateTaskAndTriggerForwardsContext:
    """Regression: CustomPromptSandboxContext.sandbox_environment_id and
    posthog_mcp_scopes were silently dropped by create_task_and_trigger, so
    least-privilege configs at call sites (e.g. Signals' GitHub-only sandbox,
    repo-selection's read_only MCP scope) had no effect downstream."""

    @staticmethod
    def _setup_team_and_user() -> tuple[Team, User]:
        org = Organization.objects.create(name="Test Org")
        team = Team.objects.create(organization=org, name="Test Team")
        user = User.objects.create(email="ctx-fwd@example.com")
        return team, user

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "ctx_env, ctx_scopes, expected_env, expected_scopes",
        [
            ("env-uuid-abc", "read_only", "env-uuid-abc", "read_only"),
            (None, None, None, None),
            (None, [], None, []),
        ],
    )
    async def test_forwards_sandbox_env_and_scopes(self, ctx_env, ctx_scopes, expected_env, expected_scopes):
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(
            team_id=team.id,
            user_id=user.id,
            repository="posthog/posthog",
            sandbox_environment_id=ctx_env,
            posthog_mcp_scopes=ctx_scopes,
        )

        mock_task = MagicMock(id=uuid4(), team_id=team.id)
        mock_task.latest_run = MagicMock(id=uuid4())
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_internals.Task.create_and_run",
            return_value=mock_task,
        ) as mock_create:
            await create_task_and_trigger("prompt", context, profile=USER)

        kwargs = mock_create.call_args.kwargs
        assert kwargs["sandbox_environment_id"] == expected_env
        assert kwargs["options"].mcp_scopes == expected_scopes

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stamp, value",
        [
            ("ai_stage", "research"),
            ("ai_stage", None),
            ("ai_agent_name", "signals-scout-errors"),
            ("ai_agent_name", None),
        ],
    )
    async def test_forwards_attribution_stamps(self, stamp, value):
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id, repository="posthog/posthog")

        mock_task = MagicMock(id=uuid4(), team_id=team.id)
        mock_task.latest_run = MagicMock(id=uuid4())
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_internals.Task.create_and_run",
            return_value=mock_task,
        ) as mock_create:
            await create_task_and_trigger("prompt", context, profile=USER, **{stamp: value})

        assert mock_create.call_args.kwargs[stamp] == value

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("runtime", "expected_pending_message", "workflow_id_prefix"),
        [("acp", None, None), ("pi", "prompt", "eval")],
    )
    @pytest.mark.parametrize("queries", [[{"kind": "InsightVizNode"}], [None], [None, {"kind": "invalid"}]])
    async def test_public_run_preserves_runtime_and_can_poll(
        self,
        runtime: str,
        expected_pending_message: str | None,
        workflow_id_prefix: str | None,
        queries: list[dict[str, object]],
    ) -> None:
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id, runtime=runtime)

        with patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"):
            task_run = await agents_facade.create_task_and_trigger(
                "prompt", context, profile=USER, workflow_id_prefix=workflow_id_prefix, analytics_query_context=queries
            )

        persisted = await sync_to_async(TaskRun.objects.get)(id=task_run.run_id)
        assert persisted.state.get("analytics_query_context") == (
            [query for query in queries if query is not None] or None
        )
        assert persisted.state.get("pending_user_message") == expected_pending_message
        assert task_run.workflow_id == TaskRun.get_workflow_id(persisted.task_id, persisted.id, workflow_id_prefix)

        log = "\n".join([_agent_message_line("done"), _end_turn_line()])
        with (
            patch("posthog.storage.object_storage.read", return_value=log) as read_log,
            patch("asyncio.sleep", new=AsyncMock()),
        ):
            turn = await agents_facade.poll_for_turn(task_run, max_poll_seconds=10)

        assert turn.last_message == "done"
        assert turn.full_log == log
        read_log.assert_called_once_with(persisted.log_url, missing_ok=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_initialization", [False, True])
    async def test_initialization_commits_with_task_before_dispatch(self, fail_initialization: bool) -> None:
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id)
        dispatched_states: list[dict[str, object]] = []

        def initialize(run_id: UUID) -> dict[str, JsonValue]:
            assert TaskRun.objects.filter(id=run_id).exists()
            if fail_initialization:
                raise ValueError("Initialization failed")
            return {"private_ready": True}

        def observe_dispatch(*args: object, **kwargs: object) -> None:
            dispatched_states.append(TaskRun.objects.get(id=str(kwargs["run_id"])).state)

        with (
            patch(
                "products.tasks.backend.logic.services.workflow_dispatch.execute_after_commit",
                new=transaction.on_commit,
            ),
            patch(
                "products.tasks.backend.temporal.client.execute_task_processing_workflow", side_effect=observe_dispatch
            ) as dispatch,
        ):
            if fail_initialization:
                with pytest.raises(ValueError, match="Initialization failed"):
                    await _create_task_and_trigger(
                        "prompt", context, profile=USER, origin_key="trial-example", before_task_dispatch=initialize
                    )
            else:
                task, run = await _create_task_and_trigger(
                    "prompt", context, profile=USER, origin_key="trial-example", before_task_dispatch=initialize
                )
                assert task.origin_key == "trial-example"
                assert run.state["private_ready"] is True

        persisted_tasks = await sync_to_async(Task.objects.filter(team=team).count)()
        persisted_runs = await sync_to_async(TaskRun.objects.filter(team=team).count)()
        assert persisted_tasks == persisted_runs == (0 if fail_initialization else 1)
        if fail_initialization:
            dispatch.assert_not_called()
            assert dispatched_states == []
        else:
            assert dispatched_states[0]["private_ready"] is True

    @pytest.mark.asyncio
    async def test_session_files_reach_the_run_as_attachments_of_the_first_prompt(self) -> None:
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id)
        files = [SessionFile(name="main.prompt.md", content="Review the PR."), SessionFile(name="perf.md", content="Ü")]

        with (
            patch("posthog.storage.object_storage.write") as write,
            patch("posthog.storage.object_storage.tag"),
            patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"),
        ):
            _, run = await _create_task_and_trigger(
                "prompt",
                context,
                profile=USER,
                files=files,
                before_task_dispatch=lambda run_id: {"private_ready": True},
            )

        persisted = await sync_to_async(TaskRun.objects.get)(id=run.id)
        manifest = {entry["id"]: entry for entry in persisted.artifacts}
        assert persisted.state["private_ready"] is True
        assert persisted.state["pending_user_message"] == "prompt"
        assert persisted.state["pending_user_message_id"]
        assert [manifest[artifact_id]["name"] for artifact_id in persisted.state["pending_user_artifact_ids"]] == [
            "main.prompt.md",
            "perf.md",
        ]
        written = {call.args[0]: call.args[1] for call in write.call_args_list}
        assert [written[entry["storage_path"]] for entry in manifest.values()] == [b"Review the PR.", "Ü".encode()]

    @pytest.mark.asyncio
    async def test_caller_options_reach_the_state_the_agent_server_reads(self) -> None:
        # The agent server sees only allowlisted state keys, so a dropped key silently keeps the Codex default.
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(
            team_id=team.id,
            user_id=user.id,
            codex_max_subagents=9,
            codex_shared_prompt_cache=True,
            disable_skills=True,
            custom_image_id="00000000-0000-0000-0000-000000000001",
        )

        with patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"):
            task_run = await agents_facade.create_task_and_trigger("prompt", context, profile=USER)

        persisted = await sync_to_async(TaskRun.objects.get)(id=task_run.run_id)
        assert persisted.state["custom_image_id"] == "00000000-0000-0000-0000-000000000001"
        public_state = _public_task_run_state(persisted.state)
        assert public_state["codex_max_subagents"] == 9
        assert public_state["codex_shared_prompt_cache"] is True
        assert public_state["disable_skills"] is True

    @pytest.mark.asyncio
    async def test_checkout_free_read_grant_is_persisted_at_task_creation(self) -> None:
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(
            team_id=team.id,
            user_id=user.id,
            github_access=GithubAccess.READ,
            github_read_repositories=("example/repo",),
        )
        with patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"):
            run = await agents_facade.create_task_and_trigger("prompt", context, profile=USER)
        saved = await sync_to_async(TaskRun.objects.get)(id=run.run_id)
        assert saved.state["github_read_access"] is True
        assert saved.state["github_access_repositories"] == ["example/repo"]

    @pytest.mark.asyncio
    async def test_a_run_without_github_attaches_no_github_credential(self) -> None:
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id, github_access=GithubAccess.NONE)

        with patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"):
            task_run = await agents_facade.create_task_and_trigger("prompt", context, profile=USER)

        task = await sync_to_async(Task.objects.get)(id=task_run.task_id)
        # The profile allows GitHub, so only the run's own limit keeps the credential out of the sandbox.
        assert task.github_access_limit == GithubAccess.NONE
        assert task.github_integration_id is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("output_schema", "expected_flag"), [({"type": "object"}, True), (None, None)])
    async def test_marks_a_schema_run_as_ended_by_the_caller(self, output_schema, expected_flag):
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(team_id=team.id, user_id=user.id)

        with patch("products.tasks.backend.temporal.client.execute_task_processing_workflow"):
            task_run = await agents_facade.create_task_and_trigger(
                "prompt", context, profile=USER, output_schema=output_schema
            )

        persisted = await sync_to_async(TaskRun.objects.get)(id=task_run.run_id)
        assert persisted.state.get("caller_ends_run") is expected_flag

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "model, runtime_adapter, reasoning_effort, initial_permission_mode",
        [
            ("gpt-5.5", "codex", "xhigh", "full-access"),
            (None, None, None, None),
        ],
    )
    async def test_forwards_model_runtime_and_reasoning_effort(
        self, model, runtime_adapter, reasoning_effort, initial_permission_mode
    ):
        # These routing/permission fields must all reach create_and_run: the agent server derives the
        # provider from the runtime, picks the effort per (runtime, model), and needs full-access so a
        # headless Codex run doesn't stall on an MCP approval prompt. Dropping any one silently degrades
        # a pinned run — reasoning_effort and initial_permission_mode were each unforwarded at one point.
        team, user = await sync_to_async(self._setup_team_and_user)()
        context = CustomPromptSandboxContext(
            team_id=team.id,
            user_id=user.id,
            repository="posthog/posthog",
            model=model,
            runtime_adapter=runtime_adapter,
            reasoning_effort=reasoning_effort,
            initial_permission_mode=initial_permission_mode,
        )

        mock_task = MagicMock(id=uuid4(), team_id=team.id)
        mock_task.latest_run = MagicMock(id=uuid4())
        with patch(
            "products.tasks.backend.logic.services.custom_prompt_internals.Task.create_and_run",
            return_value=mock_task,
        ) as mock_create:
            await create_task_and_trigger("prompt", context, profile=USER)

        options = mock_create.call_args.kwargs["options"]
        assert (
            options.model,
            options.adapter,
            options.reasoning_effort,
            options.permission_mode,
        ) == (model, runtime_adapter, reasoning_effort, initial_permission_mode)


@parameterized.expand(
    [
        ("required_field", '{"value": "ok"}', _Resp, _Resp(value="ok")),
        # Every field has a default, so the envelope would validate as an empty answer.
        ("all_fields_defaulted", '{"values": ["ok"]}', _DefaultedResp, _DefaultedResp(values=["ok"])),
    ]
)
def test_parse_and_validate_reads_past_an_earlier_object(_name, answer, model, expected):
    # A turn that ran a tool holds the tool's envelope before the answer. The first object used to
    # win, so validation failed on the envelope instead of reading the answer at the end.
    text = f'{{"type": "error", "message": "query failed"}}\nHere is the answer:\n{answer}'

    assert MultiTurnSession._parse_and_validate(text, model, label="initial turn") == expected


class TestMultiTurnSessionStartFallback:
    """start() salvages an end-turn the agent produced but that didn't validate against the
    model (empty, prose, or malformed JSON) via fallback_from_text, instead of failing the
    whole run. Without a fallback — or on a cancellation — it still fails and ends the run."""

    def _fake_session(self) -> MultiTurnSession:
        session = MultiTurnSession(
            task=object(),  # type: ignore[arg-type]
            task_run=FakeTaskRun(),  # type: ignore[arg-type]
            _workflow_handle=AsyncMock(),
        )
        session.end = AsyncMock()  # type: ignore[method-assign]
        return session

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry_reply", [None, "Updated conclusion from the second turn."])
    @pytest.mark.parametrize(
        "prose",
        ["No anomalies this run.", '{"value": {"private-rejected-key": "private-rejected-value"}}'],
    )
    async def test_salvages_unparseable_text_with_fallback(
        self, retry_reply: str | None, prose: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        # _Resp requires a JSON object with `value`; prose can't validate, so the fallback
        # builds the model from the raw close-out text instead of failing the run.
        session = self._fake_session()
        session.send_followup_raw = AsyncMock(return_value=retry_reply)  # type: ignore[method-assign]

        with (
            caplog.at_level(logging.WARNING),
            patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, prose))),
        ):
            returned_session, parsed = await MultiTurnSession.start(
                prompt="x",
                context=MagicMock(),
                model=_Resp,
                profile=USER,
                fallback_from_text=lambda text: _Resp(value=text),
                json_retry_prompt="Return JSON" if retry_reply is not None else None,
            )

        assert returned_session is session
        assert parsed == _Resp(value=retry_reply if retry_reply is not None else prose)
        assert "private-rejected-key" not in caplog.text
        assert "private-rejected-value" not in caplog.text
        # A salvaged run is NOT ended as failed — the caller persists the result and ends normally.
        session.end.assert_not_awaited()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_fails_and_ends_run_without_fallback(self):
        session = self._fake_session()

        with patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, "prose only"))):
            with pytest.raises(ValueError):
                await MultiTurnSession.start(prompt="x", context=MagicMock(), model=_Resp, profile=USER)

        session.end.assert_awaited_once()  # type: ignore[attr-defined]
        assert session.end.await_args.kwargs.get("status") == "failed"  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_valid_json_parses_without_invoking_fallback(self):
        session = self._fake_session()
        fallback = MagicMock()

        with patch.object(
            MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, json.dumps({"value": "ok"})))
        ):
            _, parsed = await MultiTurnSession.start(
                prompt="x", context=MagicMock(), model=_Resp, profile=USER, fallback_from_text=fallback
            )

        assert parsed == _Resp(value="ok")
        fallback.assert_not_called()
        session.end.assert_not_awaited()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_raising_fallback_ends_run_instead_of_escaping(self):
        # A fallback that itself raises (e.g. a stricter model that also rejects the raw text)
        # must not escape start() before teardown — the run is ended as failed, not left wedged.
        session = self._fake_session()

        def boom(_text: str) -> _Resp:
            raise ValueError("stricter model rejects raw text too")

        with patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, "prose only"))):
            with pytest.raises(ValueError):
                await MultiTurnSession.start(
                    prompt="x", context=MagicMock(), model=_Resp, profile=USER, fallback_from_text=boom
                )

        session.end.assert_awaited_once()  # type: ignore[attr-defined]
        assert session.end.await_args.kwargs.get("status") == "failed"  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_cancellation_never_salvages(self):
        # A Temporal cancellation must propagate and fail the run even when a fallback is set —
        # salvaging a cancelled turn would mask a genuine timeout as a degraded success.
        session = self._fake_session()
        fallback = MagicMock()

        with (
            patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, "some text"))),
            patch.object(MultiTurnSession, "_parse_and_validate", side_effect=asyncio.CancelledError()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await MultiTurnSession.start(
                    prompt="x", context=MagicMock(), model=_Resp, profile=USER, fallback_from_text=fallback
                )

        fallback.assert_not_called()
        session.end.assert_awaited_once()  # type: ignore[attr-defined]

    @parameterized.expand(
        [
            ("retry_recovers", json.dumps({"value": "ok"}), _Resp(value="ok")),
            ("retry_still_prose", "still prose", None),
        ]
    )
    @pytest.mark.asyncio
    async def test_json_retry_prompt_asks_once_on_the_same_session(
        self, _name: str, retry_reply: str, expected: _Resp | None
    ) -> None:
        session = self._fake_session()
        followup_mock = AsyncMock(return_value=retry_reply)
        session.send_followup_raw = followup_mock  # type: ignore[method-assign]

        with patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, "prose only"))):
            if expected is None:
                with pytest.raises(ValueError):
                    await MultiTurnSession.start(
                        prompt="x", context=MagicMock(), model=_Resp, profile=USER, json_retry_prompt="JSON"
                    )
            else:
                _, parsed = await MultiTurnSession.start(
                    prompt="x", context=MagicMock(), model=_Resp, profile=USER, json_retry_prompt="JSON"
                )
                assert parsed == expected

        followup_mock.assert_awaited_once()
        assert followup_mock.await_args is not None
        assert followup_mock.await_args.args[0].startswith("JSON")
        assert "Return only JSON" in followup_mock.await_args.args[0]
        if expected is None:
            assert session.end.await_args.kwargs.get("status") == "failed"  # type: ignore[attr-defined]
        else:
            session.end.assert_not_awaited()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure", [RuntimeError("poll timed out"), ValueError("poll failed"), asyncio.CancelledError()]
    )
    async def test_failed_json_retry_turn_never_salvages(self, failure: BaseException) -> None:
        # A retry turn that times out is an execution failure, so the fallback must not turn it into a result.
        session = self._fake_session()
        session.send_followup_raw = AsyncMock(side_effect=failure)  # type: ignore[method-assign]
        fallback = MagicMock()

        with patch.object(MultiTurnSession, "start_raw", new=AsyncMock(return_value=(session, "prose only"))):
            with pytest.raises(type(failure)):
                await MultiTurnSession.start(
                    prompt="x",
                    context=MagicMock(),
                    model=_Resp,
                    profile=USER,
                    json_retry_prompt="JSON",
                    fallback_from_text=fallback,
                )

        fallback.assert_not_called()
        assert session.end.await_args.kwargs.get("status") == "failed"  # type: ignore[attr-defined]


class TestPollForTurnConnectionDrop:
    """poll_for_turn runs for many minutes while the activity's pooled DB connection sits idle;
    pgbouncer can drop it underneath the in-loop `TaskRun.objects.get` refreshes. Those reads must
    reconnect transparently instead of aborting the whole report run with an OperationalError."""

    @pytest.mark.asyncio
    async def test_in_loop_refresh_reconnects_after_dropped_connection(self):
        # First poll has an agent_message but no end_turn -> falls through to the in-loop TaskRun
        # refresh, whose first ORM read hits a dropped pooled connection. The retry must reconnect
        # and observe the now-terminal status so the run drains cleanly instead of crashing.
        log = "\n".join([_agent_message_line("connection-drop summary"), _usage_update_line()])
        completed = FakeTaskRun(status=TaskRun.Status.COMPLETED)
        get_mock = MagicMock(side_effect=[OperationalError("server closed the connection unexpectedly"), completed])

        # settings.TEST gates the close_old_connections() call (it health-checks live
        # connections, which trips the test DB-access guard), so flip it off to exercise
        # the real reconnect path.
        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.settings.TEST", False),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.close_old_connections") as close_conns,
            patch("products.tasks.backend.models.TaskRun.objects.get", new=get_mock),
        ):
            turn = await poll_for_turn(FakeTaskRun(), skip_lines=0)

        assert turn.last_message == "connection-drop summary"
        # Read was retried after the drop, and the staleness guard ran before each attempt.
        assert get_mock.call_count == 2
        assert close_conns.call_count == 2

    @pytest.mark.asyncio
    async def test_persistent_connection_failure_propagates(self):
        # A genuinely dead pool (both attempts fail) must still surface — the guard retries once,
        # it is not an infinite reconnect loop that masks a real outage.
        log = "\n".join([_agent_message_line("partial"), _usage_update_line()])
        get_mock = MagicMock(side_effect=OperationalError("server closed the connection unexpectedly"))

        with (
            patch("posthog.storage.object_storage.read", return_value=log),
            patch("asyncio.sleep", new=AsyncMock()),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.POLL_INTERVAL_SECONDS", 0),
            patch("products.tasks.backend.logic.services.custom_prompt_internals.close_old_connections"),
            patch("products.tasks.backend.models.TaskRun.objects.get", new=get_mock),
        ):
            with pytest.raises(OperationalError):
                await poll_for_turn(FakeTaskRun(), skip_lines=0)

        assert get_mock.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [Task.OriginProduct.SIGNAL_REPORT, Task.OriginProduct.SIGNALS_SCOUT])
@pytest.mark.parametrize("rpc_status", [None, RPCStatusCode.NOT_FOUND, RPCStatusCode.UNAVAILABLE])
async def test_pipeline_session_releases_activity_slot_after_signalling(
    origin: str, rpc_status: RPCStatusCode | None
) -> None:
    handle = AsyncMock()
    if rpc_status is not None:
        handle.signal.side_effect = RPCError("completion signal failed", rpc_status, b"")
    session = MultiTurnSession(task=MagicMock(origin_product=origin), task_run=MagicMock(), _workflow_handle=handle)
    await session.end()
    handle.signal.assert_awaited_once()
    handle.result.assert_not_awaited()
