import json
import uuid

from django.test import SimpleTestCase

from parameterized import parameterized

from products.tasks.backend.logic.message_edit import (
    AttachedArtifact,
    EditedMessage,
    cleared_after,
    edited_message_at,
    edited_message_content,
    history_segments,
    is_agent_command,
    message_start,
    position_from_end,
    removed_message_count,
    removed_turns_change_project,
    turn_is_complete,
)
from products.tasks.backend.models import TaskRun


def _user_message(content: object) -> str:
    return json.dumps({"notification": {"method": "_posthog/user_message", "params": {"content": content}}})


def _session_update(update: dict) -> str:
    return json.dumps({"notification": {"method": "session/update", "params": {"update": update}}})


def _prompt(text: str) -> str:
    return json.dumps(
        {"notification": {"method": "session/prompt", "id": 2, "params": {"prompt": [{"type": "text", "text": text}]}}}
    )


def _echo(text: str) -> str:
    return _session_update({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}})


def _console() -> str:
    return json.dumps({"notification": {"method": "_posthog/console", "params": {"level": "info", "message": "x"}}})


CONTEXT = "<posthog_untrusted_context>\ninsight abc\n</posthog_untrusted_context>"


def _attachment(kind: str, run_id: str, artifact_id: str) -> dict:
    return {"type": kind, "uri": f"file:///tmp/workspace/.posthog/attachments/{run_id}/{artifact_id}/chart.png"}


class TestHistorySegments(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_cut_keeps_every_run", [None, None, None], [(0, None), (1, None), (2, None)]),
            ("cut_in_the_parent_truncates_it", [None, None, (1, 4)], [(0, None), (1, 4), (2, None)]),
            ("cut_in_an_older_run_drops_the_runs_after_it", [None, None, None, (1, 4)], [(0, None), (1, 4), (3, None)]),
            (
                "a_later_cut_applies_on_top_of_an_earlier_one",
                [None, None, None, (1, 4), (3, 2)],
                [(0, None), (1, 4), (3, 2), (4, None)],
            ),
            ("a_later_cut_can_reach_past_an_earlier_one", [None, None, (1, 4), (0, 3)], [(0, 3), (3, None)]),
            ("cut_whose_run_is_missing_drops_every_earlier_run", [None, None, "missing"], [(2, None)]),
        ]
    )
    def test_applies_edit_cuts(self, _name: str, cuts: list, expected: list[tuple[int, int | None]]) -> None:
        runs = [TaskRun(id=uuid.uuid4(), state={}) for _ in cuts]
        for run, cut in zip(runs, cuts):
            if cut == "missing":
                run.state = {"edit_cut": {"run_id": str(uuid.uuid4()), "index": 0}}
            elif cut is not None:
                run.state = {"edit_cut": {"run_id": str(runs[cut[0]].id), "index": cut[1]}}

        segments = history_segments(runs)

        self.assertEqual([(runs.index(segment.run), segment.end) for segment in segments], expected)


class TestMessageStart(SimpleTestCase):
    @parameterized.expand(
        [
            ("cuts_at_the_prompt_that_sent_the_message", [_console(), _prompt("hello"), _echo("hello")], 2, 1),
            (
                "cuts_at_the_prompt_across_progress_entries",
                [_prompt(f"{CONTEXT}\n\nhello"), _console(), _echo("hello")],
                2,
                0,
            ),
            ("keeps_a_prompt_for_another_message", [_prompt("earlier"), _echo("hello")], 1, 1),
            (
                "stops_at_the_previous_turn",
                [_prompt("hello"), _echo("hello"), _session_update({"sessionUpdate": "agent_message"}), _echo("hello")],
                3,
                3,
            ),
            ("no_prompt_cuts_at_the_message", [_user_message("hello")], 0, 0),
        ]
    )
    def test_message_start(self, _name: str, entries: list[str], index: int, expected: int) -> None:
        self.assertEqual(message_start(entries, index), expected)


class TestEditedMessageAt(SimpleTestCase):
    @parameterized.expand(
        [
            ("plain_user_message", [_user_message("hello")], 0, EditedMessage(text="hello", context="", mode=None)),
            (
                "keeps_the_context_blocks_apart",
                [_user_message(f"{CONTEXT}\n\nhello")],
                0,
                EditedMessage(text="hello", context=CONTEXT, mode=None),
            ),
            (
                "reads_text_blocks",
                [_user_message([{"type": "text", "text": f"{CONTEXT}\n\nhello"}])],
                0,
                EditedMessage(text="hello", context=CONTEXT, mode=None),
            ),
            (
                "echo_form_opens_a_turn_too",
                [_session_update({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "hi"}})],
                0,
                EditedMessage(text="hi", context="", mode=None),
            ),
            (
                "takes_the_last_mode_set_before_the_message",
                [
                    _session_update({"sessionUpdate": "current_mode_update", "currentModeId": "plan"}),
                    _session_update({"sessionUpdate": "current_mode_update", "currentModeId": "acceptEdits"}),
                    _user_message("hello"),
                    _session_update({"sessionUpdate": "current_mode_update", "currentModeId": "default"}),
                ],
                2,
                EditedMessage(text="hello", context="", mode="acceptEdits"),
            ),
            ("assistant_entry_is_not_a_message", [_session_update({"sessionUpdate": "agent_message"})], 0, None),
            (
                "resume_prompt_is_not_a_message",
                [_user_message("You are resuming a previous conversation. Earlier turns follow.")],
                0,
                None,
            ),
            (
                "collects_the_files_of_the_message_and_its_echo_once",
                [
                    _user_message([{"type": "text", "text": "hello"}, _attachment("resource_link", "run-a", "art-1")]),
                    _session_update(
                        {
                            "sessionUpdate": "user_message_chunk",
                            "content": _attachment("resource_link", "run-a", "art-1"),
                        }
                    ),
                    _session_update(
                        {"sessionUpdate": "user_message_chunk", "content": _attachment("image", "run-a", "art-2")}
                    ),
                    _session_update(
                        {
                            "sessionUpdate": "user_message_chunk",
                            "content": {"type": "resource_link", "uri": "file:///repo/notes.md"},
                        }
                    ),
                    _session_update(
                        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ok"}}
                    ),
                    _user_message([{"type": "text", "text": "next"}, _attachment("resource_link", "run-a", "art-3")]),
                ],
                0,
                EditedMessage(
                    text="hello",
                    context="",
                    mode=None,
                    artifacts=(
                        AttachedArtifact(run_id="run-a", artifact_id="art-1"),
                        AttachedArtifact(run_id="run-a", artifact_id="art-2"),
                    ),
                ),
            ),
            ("index_past_the_log", [_user_message("hello")], 1, None),
        ]
    )
    def test_reads_the_message(
        self, _name: str, entries: list[str], index: int, expected: EditedMessage | None
    ) -> None:
        self.assertEqual(edited_message_at(entries, index), expected)

    @parameterized.expand(
        [
            ("without_context", EditedMessage(text="a", context="", mode=None), "b"),
            ("with_context", EditedMessage(text="a", context=CONTEXT, mode=None), f"{CONTEXT}\n\nb"),
        ]
    )
    def test_new_content_keeps_the_context(self, _name: str, message: EditedMessage, expected: str) -> None:
        self.assertEqual(edited_message_content(message, "b"), expected)


TURN_COMPLETE = json.dumps({"notification": {"method": "_posthog/turn_complete", "params": {"stopReason": "end_turn"}}})


class TestTurnIsComplete(SimpleTestCase):
    @parameterized.expand(
        [
            ("booting_run_has_no_finished_turn", [], False),
            (
                "answer_still_streaming",
                [_user_message("hi"), _session_update({"sessionUpdate": "agent_message"})],
                False,
            ),
            (
                "turn_completed",
                [_user_message("hi"), _session_update({"sessionUpdate": "agent_message"}), TURN_COMPLETE],
                True,
            ),
            ("a_follow_up_reopens_the_turn", [_user_message("hi"), TURN_COMPLETE, _user_message("and then?")], False),
            (
                "echo_chunk_reopens_the_turn",
                [
                    TURN_COMPLETE,
                    _session_update({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "x"}}),
                ],
                False,
            ),
        ]
    )
    def test_reads_the_last_turn(self, _name: str, entries: list[str], expected: bool) -> None:
        self.assertEqual(turn_is_complete(entries), expected)


CLEARED = json.dumps({"notification": {"method": "_posthog/conversation_cleared", "params": {}}})
COMPACTED = json.dumps({"notification": {"method": "_posthog/compact_boundary", "params": {}}})


class TestEditRules(SimpleTestCase):
    @parameterized.expand(
        [
            ("compact", "/compact", True),
            ("command_with_arguments", "  /review the last diff", True),
            ("namespaced_skill", "/plugin:skill", True),
            ("plain_text", "show signups", False),
            ("a_path_is_not_a_command", "/usr/bin is missing", False),
            ("slash_inside_the_text", "compare a/b", False),
        ]
    )
    def test_spots_agent_commands(self, _name: str, text: str, expected: bool) -> None:
        self.assertEqual(is_agent_command(text), expected)

    @parameterized.expand(
        [
            ("clear_later_in_the_same_run", [[_user_message("a"), CLEARED]], 0, True),
            ("clear_in_a_later_run", [[_user_message("a")], [_user_message("b"), CLEARED]], 0, True),
            ("clear_before_the_message", [[CLEARED, _user_message("a")]], 1, False),
            (
                "compaction_keeps_the_message_editable",
                [[_user_message("a"), COMPACTED], [_user_message("b")]],
                0,
                False,
            ),
        ]
    )
    def test_spots_a_clear_after_the_message(
        self, _name: str, segment_entries: list[list[str]], index: int, expected: bool
    ) -> None:
        self.assertEqual(cleared_after(segment_entries, index), expected)


def _agent_text(text: str) -> str:
    return _session_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})


def _user_echo(text: str) -> str:
    return _session_update({"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}})


TOOL_CALL = _session_update({"sessionUpdate": "tool_call", "toolCallId": "t1"})


class TestRemovedMessageCount(SimpleTestCase):
    @parameterized.expand(
        [
            ("the_last_message_removes_nothing", [[_user_message("a"), _user_echo("a")]], 0, 1),
            (
                "counts_bubbles_across_runs",
                [
                    [
                        _user_message("a"),
                        _user_echo("a"),
                        _agent_text("x"),
                        _agent_text("y"),
                        TOOL_CALL,
                        _agent_text("z"),
                    ],
                    [_user_message("b"), _user_echo("b"), _agent_text("w")],
                ],
                4,
                2,
            ),
            (
                "markers_and_resume_prompts_are_not_messages",
                [
                    [_user_message("a"), COMPACTED],
                    [
                        _user_message("You are resuming a previous conversation. Earlier turns follow."),
                        _agent_text("w"),
                    ],
                ],
                1,
                1,
            ),
        ]
    )
    def test_counts_what_the_edit_removes(
        self, _name: str, segment_entries: list[list[str]], expected: int, expected_position: int
    ) -> None:
        self.assertEqual(removed_message_count(segment_entries, 0), expected)
        self.assertEqual(position_from_end(segment_entries, 0), expected_position)


def _posthog_call(command: str, status: str, call_id: str = "c1", tool: str = "mcp__posthog__exec") -> list[str]:
    started = {"sessionUpdate": "tool_call", "toolCallId": call_id, "_meta": {"claudeCode": {"toolName": tool}}}
    return [
        _session_update({**started, "rawInput": {"command": command}}),
        _session_update({"sessionUpdate": "tool_call_update", "toolCallId": call_id, "status": status}),
    ]


READ_ONLY_TOOLS = frozenset({"execute-sql"})


class TestRemovedTurnsChangeProject(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "a_write_tool_changes_the_project",
                _posthog_call('call dashboard-create {"name": "x"}', "completed"),
                True,
            ),
            (
                "flags_before_a_read_only_tool",
                _posthog_call('call --json --confirm execute-sql {"query": "SELECT 1"}', "completed"),
                False,
            ),
            ("an_unreadable_command_counts", _posthog_call("frobnicate dashboards", "completed"), True),
            ("a_read_only_tool_does_not", _posthog_call('call execute-sql {"query": "SELECT 1"}', "completed"), False),
            ("a_failed_call_does_not", _posthog_call("call dashboard-create {}", "failed"), False),
            ("a_tool_missing_from_the_catalogue_does", _posthog_call("call brand-new-tool {}", "completed"), True),
            ("listing_tools_does_not", _posthog_call("tools", "completed"), False),
            ("searching_tools_does_not", _posthog_call("search dashboard", "completed"), False),
            ("describing_a_tool_does_not", _posthog_call("info dashboard-create", "completed"), False),
            (
                "a_direct_posthog_tool_counts_too",
                _posthog_call("", "completed", tool="mcp__posthog__dashboard-create"),
                True,
            ),
            ("another_server_does_not", _posthog_call("call dashboard-create {}", "completed", tool="Bash"), False),
        ]
    )
    def test_reads_the_removed_tool_calls(self, _name: str, calls: list[str], expected: bool) -> None:
        segments = [[_user_message("a")], [_user_message("b"), *calls]]

        self.assertEqual(removed_turns_change_project(segments, 0, READ_ONLY_TOOLS), expected)

    def test_a_change_before_the_edited_message_stays_in_the_history(self) -> None:
        segments = [[*_posthog_call("call dashboard-create {}", "completed"), _user_message("a"), _agent_text("ok")]]

        self.assertFalse(removed_turns_change_project(segments, 2, READ_ONLY_TOOLS))
