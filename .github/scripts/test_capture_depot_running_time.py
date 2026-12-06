import re
import json
import datetime as dt
import importlib.util
from collections import Counter
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).with_name("capture_depot_running_time.py")
SPEC = importlib.util.spec_from_file_location("capture_depot_running_time", SCRIPT_PATH)
assert SPEC is not None
assert SPEC.loader is not None
capture = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(capture)

ENV = {
    "GITHUB_REPOSITORY": "PostHog/posthog",
    "GITHUB_SHA": "0123456789abcdef0123456789abcdef01234567",
    "GITHUB_REF": "refs/pull/1/merge",
    "GITHUB_WORKFLOW": "Backend CI on Depot",
    "GITHUB_RUN_NUMBER": "",
    "GITHUB_RUN_ID": "42",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_ACTOR": "octocat",
    "GITHUB_EVENT_NAME": "pull_request",
}
SHOWN = {
    "workflow": {"started_at": "2026-01-01T00:00:00Z"},
    "jobs": [
        {
            "job_key": "ci-backend.yml:django_tests",
            "job_display_name": "Django Tests Pass on Depot",
            "status": "failed",
            "attempts": [{"attempt": 1, "started_at": "2026-01-01T00:20:00Z", "finished_at": "2026-01-01T00:20:05Z"}],
        },
        {
            "job_key": "ci-backend.yml:django:matrix-01",
            "job_display_name": "Django tests - Core (1/2)",
            "status": "finished",
            "attempts": [
                {"attempt": 1, "started_at": "2026-01-01T00:01:00Z", "finished_at": "2026-01-01T00:11:00Z"},
                {"attempt": 2, "started_at": "2026-01-01T00:12:00Z", "finished_at": "2026-01-01T00:19:30Z"},
            ],
        },
        {
            "job_key": "ci-backend.yml:validate-product-yamls",
            "job_display_name": "Validate product.yaml owners",
            "status": "skipped",
            "started_at": "",
            "finished_at": "2026-01-01T00:00:40Z",
            "attempts": [],
        },
        {"job_key": "ci-backend.yml:django:_dynamicMatrix", "status": "skipped", "finished_at": "2026-01-01T00:00:50Z"},
        {
            "job_key": "ci-backend.yml:calculate-running-time",
            "job_display_name": "Calculate running time",
            "status": "running",
            "attempts": [{"attempt": 1, "started_at": "2026-01-01T00:20:10Z", "finished_at": ""}],
        },
    ],
}


def test_build_events_matches_the_action_event_shape() -> None:
    now = dt.datetime(2026, 1, 1, 0, 21, 30, tzinfo=dt.UTC)

    events = capture.build_events(SHOWN, "https://depot.dev/orgs/org/workflows/wf", "django_tests", ENV, now)

    group = {"workflow_run": "PostHog/posthog/42"}
    assert events[0] == {
        "distinct_id": "posthog-github-action",
        "timestamp": "2026-01-01T00:21:30.000+00:00",
        "event": "posthog-ci-running-time",
        "properties": {
            "duration_seconds": 1290,
            "url": "https://depot.dev/orgs/org/workflows/wf",
            "attempt": 1,
            "started_at": "2026-01-01T00:00:00Z",
            "conclusion": "failure",
            "runner": "depot-ci",
            "sha": ENV["GITHUB_SHA"],
            "ref": "refs/pull/1/merge",
            "workflow": "Backend CI on Depot",
            "runNumber": None,
            "runId": 42,
            "repository": "posthog",
            "repositoryOwner": "PostHog",
            "actor": "octocat",
            "actor_type": "human",
            "eventName": "pull_request",
            "$groups": group,
        },
    }
    assert events[1]["event"] == "$groupidentify"
    assert events[1]["distinct_id"] == "$workflow_run_PostHog/posthog/42"
    assert events[1]["properties"]["$group_set"] == {"conclusion": "failure"}
    assert events[1]["options"] == {"process_person_profile": True}
    assert [
        (e["properties"]["name"], e["properties"]["duration_seconds"], e["properties"]["conclusion"])
        for e in events[2:]
    ] == [
        ("Django Tests Pass on Depot", 5, "failure"),
        ("Django tests - Core (1/2)", 450, "success"),
        ("Validate product.yaml owners", 0, "skipped"),
    ]
    assert all(e["event"] == "posthog-ci-running-time-job" and e["properties"]["$groups"] == group for e in events[2:])


UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def test_capture_request_sends_the_events_as_a_capture_v1_batch() -> None:
    now = dt.datetime(2026, 1, 1, 0, 21, 30, tzinfo=dt.UTC)
    events = capture.build_events(SHOWN, "https://depot.dev/orgs/org/workflows/wf", "django_tests", ENV, now)

    request = capture.capture_request("phc_test", events, now)

    assert request.full_url == "https://us.i.posthog.com/i/v1/analytics/events"
    assert request.get_method() == "POST"
    headers = {name.lower(): value for name, value in request.header_items()}
    assert headers == {
        "authorization": "Bearer phc_test",
        "content-type": "application/json",
        "user-agent": "posthog-ci-depot-running-time/1.0",
        "posthog-sdk-info": "posthog-ci-depot-running-time/1.0",
        "posthog-attempt": "1",
        "posthog-request-id": headers["posthog-request-id"],
        "posthog-request-timestamp": "2026-01-01T00:21:30.000+00:00",
    }
    assert UUID.match(headers["posthog-request-id"])
    body = json.loads(request.data)
    assert body["created_at"] == "2026-01-01T00:21:30.000+00:00"
    assert [{k: v for k, v in event.items() if k != "uuid"} for event in body["batch"]] == events
    uuids = [event["uuid"] for event in body["batch"]]
    assert all(UUID.match(u) for u in uuids)
    assert len(set(uuids)) == len(events)


UUIDS = ["a", "b", "c", "d", "e"]


@pytest.mark.parametrize(
    "results, expected",
    [
        (
            {
                "a": {"result": "ok"},
                "b": {"result": "warning", "details": "personless"},
                "c": {"result": "ok"},
                "d": {"result": "ok"},
                "e": {"result": "ok"},
            },
            Counter(),
        ),
        (
            {
                "a": {"result": "drop", "details": "invalid_options"},
                "b": {"result": "drop", "details": "invalid_options"},
                "c": {"result": "retry", "details": "kafka_unavailable"},
                "d": {"result": "drop", "details": "bad\n::set-output"},
                "e": {"result": "ok"},
            },
            Counter({"drop (invalid_options)": 2, "retry (kafka_unavailable)": 1, "drop (no details)": 1}),
        ),
        (
            {"a": {"result": "ok"}, "b": {"result": "ok"}, "c": {"result": "ok"}, "x": {"result": "ok"}},
            Counter({"unconfirmed (no result for the event)": 2}),
        ),
    ],
)
def test_not_stored_counts_events_capture_did_not_confirm(results: dict, expected: Counter) -> None:
    assert capture.not_stored(json.dumps({"results": results}).encode(), UUIDS) == expected


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"results": []}'])
def test_not_stored_treats_an_unreadable_body_as_unconfirmed(body: bytes) -> None:
    assert capture.not_stored(body, UUIDS) == Counter({"unconfirmed (unreadable response)": 5})


def test_send_batch_refuses_redirects() -> None:
    now = dt.datetime(2026, 1, 1, 0, 21, 30, tzinfo=dt.UTC)
    events = capture.build_events(SHOWN, "https://depot.dev/orgs/org/workflows/wf", "django_tests", ENV, now)
    opener = capture.urllib.request.build_opener(capture._NoRedirect)
    redirect = capture._NoRedirect().redirect_request(
        capture.capture_request("phc_test", events, now), None, 302, "Found", {}, "https://elsewhere.example.com/"
    )
    assert redirect is None
    assert any(isinstance(h, capture._NoRedirect) for h in opener.handlers)
