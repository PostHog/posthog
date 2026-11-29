from typing import Any

import requests
from parameterized import parameterized

from products.warehouse_sources.sources.northpass_lms._config import NorthpassLMSSourceConfig
from products.warehouse_sources.sources.northpass_lms.northpass_lms import (
    NorthpassQuizLogEmptyError,
    NorthpassResumeConfig,
    _build_url,
    _make_child_flattener,
    _make_quiz_attempt_flattener,
    _make_relationship_flattener,
)
from products.warehouse_sources.sources.northpass_lms.settings import QUIZ_LOG_EMPTY_MESSAGE
from products.warehouse_sources.sources.northpass_lms.source import NorthpassLMSSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, route


def _resp(body: dict[str, Any], status: int = 200) -> ScriptedResponse:
    return ScriptedResponse(status=status, json=body)


def _page(items: list[dict[str, Any]], next_url: str | None = None) -> ScriptedResponse:
    links = {"next": next_url} if next_url else {}
    return _resp({"data": items, "links": links})


def _driver() -> SourceDriver:
    return SourceDriver(NorthpassLMSSource(), NorthpassLMSSourceConfig(api_key="key"))


COURSES_P1 = "https://api.northpass.com/v2/courses?limit=100"
COURSES_P2 = "https://api.northpass.com/v2/courses?page=2&limit=100"


class TestBuildUrl:
    @parameterized.expand(
        [
            ("no_params", {}, "https://api.northpass.com/v2/courses"),
            ("encodes_params", {"limit": 100}, "https://api.northpass.com/v2/courses?limit=100"),
        ]
    )
    def test_build_url(self, _name, params, expected):
        assert _build_url("/courses", params) == expected


class TestRelationshipFlattener:
    @parameterized.expand(
        [
            ("no_relationships_block", {"type": "x", "attributes": {"created_at": "t"}}),
            ("relationship_missing", {"type": "x", "relationships": {"person": {"data": {"id": "p1"}}}}),
            ("relationship_data_null", {"type": "x", "relationships": {"activity": {"data": None}}}),
        ]
    )
    def test_missing_relationship_still_emits_column(self, _name, item):
        flatten = _make_relationship_flattener({"activity": "activity_id"})
        row = flatten(item)

        # The column must exist (as None) even when the event has no such relationship, so the
        # table schema stays stable across heterogeneous event types.
        assert row["activity_id"] is None


class TestChildFlattener:
    def test_renames_injected_parent_id_and_flattens(self):
        flatten = _make_child_flattener("courses", "course_id")
        # include_from_parent injects the parent id under `_courses_id`.
        row = flatten({"id": "e1", "type": "course_enrollments", "attributes": {"progress": 30}, "_courses_id": "c1"})

        assert row["course_id"] == "c1"
        assert row["progress"] == 30
        assert "_courses_id" not in row


class TestTopLevelPagination:
    def test_resumes_from_saved_next_url(self) -> None:
        result = _driver().run(
            "courses", [_page([{"id": "2"}])], resume_state=NorthpassResumeConfig(next_url=COURSES_P2)
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["2"]
        # The first page is skipped entirely — resume starts at the saved URL.
        assert result.urls == [COURSES_P2]

    def test_properties_endpoint_sends_no_page_size(self) -> None:
        # The /properties endpoints document no `limit`, so the request must not carry the default one.
        result = _driver().run("person_properties", [_page([{"id": "p1", "attributes": {"properties": {"a": 1}}}])])

        assert result.raised is None
        assert result.urls == ["https://api.northpass.com/v2/properties/people"]
        assert result.rows[0]["properties"] == {"a": 1}

    @parameterized.expand(
        [
            ("attacker_host", "https://evil.example.com/steal?limit=100"),
            ("subdomain_spoof", "https://api.northpass.com.evil.com/v2/courses?page=2"),
            ("internal_metadata", "http://169.254.169.254/latest/meta-data/"),
        ]
    )
    def test_refuses_to_follow_offhost_next_link(self, _name: str, off_host_url: str) -> None:
        # A hostile upstream points `links.next` off-host; the credentialed request must never be sent.
        result = _driver().run("courses", [_page([{"id": "1"}], next_url=off_host_url)])

        # Pagination is rejected before the off-host URL ever reaches the wire.
        assert isinstance(result.raised, ValueError)
        assert off_host_url not in result.urls
        assert result.urls == [COURSES_P1]


class TestFanOut:
    def _parent_and_children(self) -> dict[str, list[ScriptedResponse]]:
        return {
            # Parent enumeration (two courses).
            "/v2/courses": [_page([{"id": "c1"}, {"id": "c2"}])],
            "/v2/courses/c1/enrollments": [_page([{"id": "e1", "attributes": {"progress": 30}}])],
            "/v2/courses/c2/enrollments": [_page([{"id": "e2", "attributes": {"progress": 60}}])],
        }

    def test_injects_parent_id_into_every_child_row(self) -> None:
        result = _driver().run("course_enrollments", route(self._parent_and_children()))

        assert result.raised is None
        by_id = {row["id"]: row for row in result.rows}
        assert by_id["e1"]["course_id"] == "c1"
        assert by_id["e2"]["course_id"] == "c2"
        # The injected parent id is what keeps the [course_id, id] primary key unique table-wide.
        assert by_id["e1"]["progress"] == 30

    def test_resumes_from_parent_bookmark_skipping_earlier_parents(self) -> None:
        result = _driver().run(
            "course_enrollments",
            route(self._parent_and_children()),
            resume_state=NorthpassResumeConfig(
                fanout_state={"completed": ["/courses/c1/enrollments"], "current": None, "child_state": None}
            ),
        )

        assert result.raised is None
        assert [row["id"] for row in result.rows] == ["e2"]
        # c1's enrollments must not be re-fetched when resuming past it.
        assert "https://api.northpass.com/v2/courses/c1/enrollments?limit=100" not in result.urls

    def test_group_memberships_link_each_person_to_their_group(self) -> None:
        def membership(membership_id: str, person_id: str) -> dict[str, Any]:
            return {
                "id": membership_id,
                "type": "memberships",
                "attributes": {"created_at": "2024-10-08T08:37:24Z"},
                "relationships": {"person": {"data": {"type": "people", "id": person_id}}},
            }

        result = _driver().run(
            "group_memberships",
            route(
                {
                    "/v2/groups": [_page([{"id": "g1"}, {"id": "g2"}])],
                    "/v2/groups/g1/memberships": [_page([membership("m1", "p1")])],
                    "/v2/groups/g2/memberships": [_page([membership("m2", "p1")])],
                }
            ),
        )

        assert result.raised is None
        assert [(row["group_id"], row["person_id"]) for row in result.rows] == [("g1", "p1"), ("g2", "p1")]

    @parameterized.expand(
        [
            (
                "group_courses",
                "group_courses",
                {
                    "/v2/groups": [_page([{"id": "g1"}])],
                    "/v2/groups/g1/courses": [
                        _page(
                            [
                                {
                                    "id": "gc1",
                                    "type": "group_courses",
                                    "attributes": {"created_at": "2024-10-08T08:37:24Z"},
                                    "relationships": {"course": {"data": {"type": "courses", "id": "c1"}}},
                                }
                            ]
                        )
                    ],
                },
                "https://api.northpass.com/v2/groups/g1/courses?limit=100",
                {"group_id": "g1", "course_id": "c1"},
            ),
            (
                # The transcript endpoint documents no page-size param, and the injected parent id
                # wins over the item's own person_id attribute.
                "transcripts_send_no_page_size",
                "transcripts",
                {
                    "/v2/people": [_page([{"id": "p1"}])],
                    "/v2/transcripts/p1": [
                        _page(
                            [
                                {
                                    "id": "t1",
                                    "type": "transcript_items",
                                    "attributes": {
                                        "person_id": "stale",
                                        "resource_type": "course",
                                        "progress_status": "completed",
                                    },
                                }
                            ]
                        )
                    ],
                },
                "https://api.northpass.com/v2/transcripts/p1",
                {"person_id": "p1", "resource_type": "course", "progress_status": "completed"},
            ),
        ]
    )
    def test_child_request_and_row_shape(
        self,
        _name: str,
        endpoint: str,
        routes: dict[str, list[ScriptedResponse]],
        child_url: str,
        expected: dict[str, Any],
    ) -> None:
        result = _driver().run(endpoint, route(routes))

        assert result.raised is None
        assert child_url in result.urls
        assert len(result.rows) == 1
        assert {key: result.rows[0][key] for key in expected} == expected

    def test_resume_starts_the_parent_listing_at_the_saved_page(self) -> None:
        people_p2 = "https://api.northpass.com/v2/people?page=2&limit=100"
        result = _driver().run(
            "transcripts",
            route(
                {
                    "/v2/people": [_page([{"id": "p2"}])],
                    "/v2/transcripts/p2": [_page([{"id": "t2", "type": "transcript_items", "attributes": {}}])],
                }
            ),
            resume_state=NorthpassResumeConfig(
                fanout_state={
                    "completed": ["/transcripts/p1"],
                    "current": None,
                    "child_state": None,
                    "parent": {"next_url": people_p2},
                }
            ),
        )

        assert result.raised is None
        # A per-person fan-out must not page through every person again on resume.
        assert result.urls[0] == people_p2
        assert [(row["person_id"], row["id"]) for row in result.rows] == [("p2", "t2")]
        # The saved state keeps the parent position, so the next resume also skips earlier pages.
        assert result.saved_states and all("parent" in state.fanout_state for state in result.saved_states)

    def test_reraises_non_404_child_error(self) -> None:
        pages = self._parent_and_children()
        pages["/v2/courses/c1/enrollments"] = [_resp({}, status=400)]
        result = _driver().run("course_enrollments", route(pages))

        assert isinstance(result.raised, requests.HTTPError)


class TestCommunicationDeliveries:
    def test_promotes_person_id(self) -> None:
        item = {
            "id": "d1",
            "type": "communication_activities",
            "attributes": {"communication_id": "academy_invitation", "created_at": "2024-10-08T08:37:15Z"},
            "relationships": {"person": {"data": {"type": "people", "id": "p1"}}},
        }

        result = _driver().run("communication_deliveries", [_page([item])])

        assert result.raised is None
        assert result.urls == ["https://api.northpass.com/v2/communications/deliveries?limit=100"]
        assert result.rows[0]["person_id"] == "p1"
        assert result.rows[0]["communication_id"] == "academy_invitation"


def _quiz_message(
    attempt_id: str | None,
    message_id: str = "m1",
    event_type: str = "quiz_completed_events",
    relationships: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A sent-webhooks log message carrying a quiz-completed event payload."""
    attributes: dict[str, Any] = {
        "value": 100,
        "created_at": "2024-10-08T08:37:45Z",
        "attempts_remaining": 0,
        "minimum_passing_score": 80,
    }
    if attempt_id is not None:
        attributes["quiz_attempt_uuid"] = attempt_id
    return {
        "id": message_id,
        "type": "webhook",
        "attributes": {
            "attempt_left": 1,
            "created_at": "2024-10-08T08:37:45.656Z",
            "received_at": "2024-10-08T08:37:45.644Z",
            "type": event_type,
            "url": "https://example.com/hook",
            "payload": {
                "data": {
                    "id": f"evt-{message_id}",
                    "type": event_type,
                    "attributes": attributes,
                    "relationships": relationships
                    if relationships is not None
                    else {
                        "quiz": {"data": {"type": "quizzes", "id": "q1"}},
                        "course": {"data": {"type": "courses", "id": "c1"}},
                        "person": {"data": {"type": "people", "id": "p1"}},
                        "activity": {"data": {"type": "activities", "id": "a1"}},
                    },
                }
            },
        },
    }


def _message_without_payload() -> dict[str, Any]:
    message = _quiz_message("at1")
    del message["attributes"]["payload"]
    return message


class TestQuizAttemptFlattener:
    @parameterized.expand(
        [
            ("other_event_type", _quiz_message("at1", event_type="course_completed_events")),
            ("no_payload", _message_without_payload()),
            ("payload_without_attempt_uuid", _quiz_message(None)),
        ]
    )
    def test_drops_unusable_messages(self, _name, message):
        # A message that can't yield an attempt row must be dropped, not emitted — a row without an
        # `id` would fail the fan-out's parent resolution and corrupt the primary key.
        assert _make_quiz_attempt_flattener(set())(message) == []


WEBHOOKS_URL = "https://api.northpass.com/v2/webhooks?filter%5Btype%5D%5Bin%5D=quiz_completed_events&limit=50"


class TestQuizAttemptsAndAnswers:
    def _log_and_answers(self) -> dict[str, list[ScriptedResponse]]:
        return {
            "/v2/webhooks": [
                _page(
                    [
                        _quiz_message("at1", message_id="m1"),
                        # A second delivery of the same attempt (another subscribed endpoint) and a
                        # non-quiz message that slipped past the server-side type filter.
                        _quiz_message("at1", message_id="m2"),
                        _quiz_message("at9", message_id="m3", event_type="course_completed_events"),
                        _quiz_message("at2", message_id="m4"),
                    ]
                )
            ],
            "/v2/quiz_attempts/at1/answers": [
                _page(
                    [
                        {
                            "id": "ans1",
                            "type": "learner_answers",
                            "attributes": {
                                "value": "New Answer",
                                "correct": False,
                                "created_at": "2024-10-08T08:37:34Z",
                            },
                            "relationships": {
                                "question": {"data": {"type": "questions/choose", "id": "qq1"}},
                                "quiz_attempt": {"data": {"type": "quiz_attempts", "id": "at1"}},
                            },
                        }
                    ]
                )
            ],
            "/v2/quiz_attempts/at2/answers": [
                # No question relationship: the promoted column must still exist (as None).
                _page([{"id": "ans2", "type": "learner_answers", "attributes": {"correct": True}}])
            ],
        }

    def test_answers_fan_out_over_attempts_from_the_log(self) -> None:
        result = _driver().run("quiz_attempt_answers", route(self._log_and_answers()))

        assert result.raised is None
        by_id = {row["id"]: row for row in result.rows}
        # Rows carry the injected attempt id (part of the primary key) and the promoted question id.
        assert by_id["ans1"]["quiz_attempt_id"] == "at1"
        assert by_id["ans1"]["question_id"] == "qq1"
        assert by_id["ans1"]["correct"] is False
        assert by_id["ans2"]["quiz_attempt_id"] == "at2"
        assert by_id["ans2"]["question_id"] is None
        # One answers request per unique attempt: the duplicate delivery and the non-quiz message
        # must not fan out.
        assert result.urls == [
            WEBHOOKS_URL,
            "https://api.northpass.com/v2/quiz_attempts/at1/answers?limit=100",
            "https://api.northpass.com/v2/quiz_attempts/at2/answers?limit=100",
        ]

    def test_empty_log_with_next_link_stops_and_raises(self) -> None:
        result = _driver().run(
            "quiz_attempts", [_page([], next_url="https://api.northpass.com/v2/webhooks?page=2&limit=50")]
        )

        assert isinstance(result.raised, NorthpassQuizLogEmptyError)
        assert QUIZ_LOG_EMPTY_MESSAGE in str(result.raised)
        assert result.urls == [WEBHOOKS_URL]

    def test_log_holding_only_other_event_types_raises(self) -> None:
        result = _driver().run(
            "quiz_attempts", [_page([_quiz_message("at9", message_id="m3", event_type="course_completed_events")])]
        )

        assert isinstance(result.raised, NorthpassQuizLogEmptyError)
        assert "quiz_attempts has no rows to sync" in str(result.raised)

    def test_answers_raise_when_the_log_holds_no_attempt(self) -> None:
        result = _driver().run("quiz_attempt_answers", [_page([])])

        assert isinstance(result.raised, NorthpassQuizLogEmptyError)
        assert "quiz_attempt_answers has no rows to sync" in str(result.raised)
        assert result.urls == [WEBHOOKS_URL]

    @parameterized.expand(
        [
            ("empty_page", _page([])),
            ("ignored_404", _resp({"errors": []}, status=404)),
        ]
    )
    def test_answers_yield_nothing_when_the_log_attempt_has_no_answers(
        self, _name: str, answers: ScriptedResponse
    ) -> None:
        answers_url = "https://api.northpass.com/v2/quiz_attempts/at1/answers?limit=100"
        result = _driver().run("quiz_attempt_answers", [_page([_quiz_message("at1")]), answers])

        assert result.raised is None
        assert result.rows == []
        assert result.urls == [WEBHOOKS_URL, answers_url]


class TestNorthpassSource:
    @parameterized.expand(
        [
            ("people", ["id"], "created_at"),
            ("courses", ["id"], "created_at"),
            ("course_enrollments", ["course_id", "id"], "enrolled_at"),
            ("learning_path_enrollments", ["learning_path_id", "id"], "enrolled_at"),
            ("activity_events", ["person_id", "activity_id", "type", "created_at"], "created_at"),
            # The v2 API exposes no timestamps on activities, so the catalog is unpartitioned.
            ("course_activities", ["course_id", "id"], None),
            ("quiz_attempts", ["id"], "created_at"),
            ("quiz_attempt_answers", ["quiz_attempt_id", "id"], "created_at"),
        ]
    )
    def test_source_response_carries_endpoint_keys_and_partitioning(
        self, endpoint: str, primary_keys: list[str], partition_key: str | None
    ) -> None:
        result = _driver().run(endpoint, always(_page([])))
        assert result.response is not None
        response = result.response
        assert response.name == endpoint
        assert response.primary_keys == primary_keys
        if partition_key is None:
            assert response.partition_keys is None
            assert response.partition_mode is None
        else:
            assert response.partition_keys == [partition_key]
            assert response.partition_mode == "datetime"
            assert response.partition_format == "month"
