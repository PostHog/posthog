from django.test import SimpleTestCase

from parameterized import parameterized

from products.conversations.backend.ai.handoff import AiHandoffReason, handoff_reason


class TestHandoffReason(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_triage", None, None),
            ("run_in_progress", {"status": "in_progress", "result": "suggested"}, None),
            ("suggested_reply", {"status": "done", "result": "suggested"}, AiHandoffReason.REPLY_READY),
            ("escalated_with_draft", {"status": "done", "result": "escalated_with_best"}, AiHandoffReason.REPLY_READY),
            (
                "reply_held_back_by_reply_mode",
                {"status": "done", "result": "persisted", "published": False},
                AiHandoffReason.REPLY_READY,
            ),
            ("reply_sent_to_customer", {"status": "done", "result": "persisted", "published": True}, None),
            ("reply_from_before_published_was_recorded", {"status": "done", "result": "persisted"}, None),
            (
                "suggested_question",
                {"status": "done", "result": "suggested_clarification"},
                AiHandoffReason.QUESTION_READY,
            ),
            ("question_sent_to_customer", {"status": "done", "result": "clarified"}, None),
            ("findings_only", {"status": "done", "result": "escalated_with_findings"}, AiHandoffReason.NEEDS_ANSWER),
            ("no_draft", {"status": "done", "result": "escalated_no_reply"}, AiHandoffReason.NEEDS_ANSWER),
            ("draft_withheld", {"status": "done", "result": "blocked_unsafe_reply"}, AiHandoffReason.NEEDS_ANSWER),
            ("skipped", {"status": "done", "result": "skipped_unactionable"}, None),
        ]
    )
    def test_reason(self, _name: str, ai_triage: dict | None, expected: AiHandoffReason | None) -> None:
        assert handoff_reason(ai_triage) == expected
