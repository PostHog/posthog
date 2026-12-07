"""Tests for hogli devex:feedback.

The framework's parametrized ``--help`` test already covers command wellformedness;
these guard the one thing it can't see — that a feedback submission still lands as a
well-formed ``hogli_feedback`` event, so the feature can't silently stop reaching the
devex project on a refactor.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from unittest.mock import patch

import requests
from click.testing import CliRunner
from hogli_commands import feedback


@pytest.fixture(autouse=True)
def local_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_var in feedback._CLOUD_TASK_ENV_VARS:
        monkeypatch.delenv(env_var, raising=False)


@pytest.fixture
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep get_anonymous_id() off the real ~/.config and pin a deterministic key.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("POSTHOG_TELEMETRY_API_KEY", "phc_test")
    monkeypatch.delenv("POSTHOG_TELEMETRY_HOST", raising=False)


def test_send_posts_wellformed_feedback_event(isolated_config: None) -> None:
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.side_effect = lambda: {
            "results": {post.call_args.kwargs["json"]["batch"][0]["uuid"]: {"result": "ok"}}
        }
        ok, err = feedback._send("reset was slow", "bug", {"environment": "local", "is_agent": True})

    assert ok and err == ""
    url = post.call_args.args[0]
    body = post.call_args.kwargs["json"]
    headers = post.call_args.kwargs["headers"]
    assert url == "https://us.i.posthog.com/i/v1/analytics/events"
    assert headers["Authorization"] == "Bearer phc_test"
    assert headers["PostHog-Sdk-Info"] == "hogli/1.0" and headers["PostHog-Attempt"] == "1"
    assert body["created_at"] == headers["PostHog-Request-Timestamp"]

    (event,) = body["batch"]
    assert event["event"] == "hogli_feedback"
    assert event["distinct_id"]
    props = event["properties"]
    assert props["message"] == "reset was slow"
    assert props["category"] == "bug"
    assert props["environment"] == "local" and props["is_agent"] is True
    # Feedback is anonymous — it must not create a person profile.
    assert event["options"] == {"process_person_profile": False}
    assert "$process_person_profile" not in props
    assert event["uuid"]


def test_send_reports_an_event_capture_did_not_store(isolated_config: None) -> None:
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.side_effect = lambda: {
            "results": {
                post.call_args.kwargs["json"]["batch"][0]["uuid"]: {"result": "drop", "details": "invalid_options"}
            }
        }
        ok, err = feedback._send("reset was slow", None, {})

    assert not ok
    assert err == "capture did not store it: drop (invalid_options)"


def test_opt_out_uses_ephemeral_distinct_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Feedback still sends under DO_NOT_TRACK (explicit action), but must not mint or
    # persist a durable anonymous id on disk just to do it.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    monkeypatch.setenv("POSTHOG_TELEMETRY_API_KEY", "phc_test")
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.side_effect = lambda: {
            "results": {post.call_args.kwargs["json"]["batch"][0]["uuid"]: {"result": "ok"}}
        }
        ok, _ = feedback._send("hi", None, {})

    assert ok
    assert post.call_args.kwargs["json"]["batch"][0]["distinct_id"]  # a throwaway id is still sent
    assert not feedback.telemetry.get_config_path().exists()  # nothing persisted


def test_send_without_api_key_never_posts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feedback, "_endpoint", lambda: ("https://us.i.posthog.com", ""))
    with patch("hogli.telemetry.requests.post") as post:
        ok, err = feedback._send("hi", None, {})
    assert ok is False
    assert "no telemetry API key" in err
    post.assert_not_called()


def test_send_returns_error_on_network_failure(isolated_config: None) -> None:
    # A failed POST must surface as (False, msg) so the CLI exits non-zero, not crash.
    with patch("hogli.telemetry.requests.post", side_effect=requests.exceptions.Timeout("boom")):
        ok, err = feedback._send("hi", None, {})
    assert ok is False
    assert err


@pytest.mark.parametrize("env_var", feedback._CLOUD_TASK_ENV_VARS)
def test_cloud_task_skips_feedback(monkeypatch: pytest.MonkeyPatch, env_var: str) -> None:
    monkeypatch.setenv(env_var, "task-123")
    with (
        patch.object(feedback, "_context_properties") as context,
        patch.object(feedback, "_send") as send,
    ):
        result = CliRunner().invoke(feedback.devex_feedback, ["the message"])

    assert result.exit_code == 0
    assert "Skipping devex feedback" in result.output
    context.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "should_send"),
    [("y\n", True), ("n\n", False)],
    ids=["confirm_sends", "decline_aborts"],
)
def test_interactive_confirm_gate(monkeypatch: pytest.MonkeyPatch, answer: str, should_send: bool) -> None:
    # On a TTY, the preview's "Send?" prompt gates the send: 'n' must not transmit.
    monkeypatch.setattr(feedback, "_stdin_is_tty", lambda: True)
    ctx_calls: list[int] = []
    monkeypatch.setattr(feedback, "_context_properties", lambda: (ctx_calls.append(1), {})[1])
    sent: list[str] = []
    monkeypatch.setattr(feedback, "_send", lambda msg, cat, ctx: (sent.append(msg), (True, ""))[1])

    result = CliRunner().invoke(feedback.devex_feedback, ["the message"], input=answer)

    assert result.exit_code == 0
    assert bool(sent) is should_send
    # Context collection can shell out / persist cache — it must only run when sending.
    assert bool(ctx_calls) is should_send


@pytest.mark.parametrize(
    ("env_host", "manifest_host", "expected"),
    [
        ("http://env.example", "http://manifest.example", "http://env.example"),
        (None, "http://manifest.example", "http://manifest.example"),
        (None, None, feedback._DEFAULT_HOST),
    ],
    ids=["env_override_wins", "manifest_fallback", "default_host_fallback"],
)
def test_endpoint_host_precedence(
    monkeypatch: pytest.MonkeyPatch, env_host: str | None, manifest_host: str | None, expected: str
) -> None:
    if env_host is None:
        monkeypatch.delenv("POSTHOG_TELEMETRY_HOST", raising=False)
    else:
        monkeypatch.setenv("POSTHOG_TELEMETRY_HOST", env_host)
    monkeypatch.setenv("POSTHOG_TELEMETRY_API_KEY", "phc_test")
    # Omit the host key entirely when manifest_host is None so the `.get(..., default)`
    # fallback is exercised, rather than storing an explicit None that shadows it.
    telemetry_cfg: dict[str, str] = {"api_key": "phc_manifest"}
    if manifest_host is not None:
        telemetry_cfg["host"] = manifest_host
    with patch.object(feedback, "get_manifest") as gm:
        gm.return_value.config = {"telemetry": telemetry_cfg}
        host, _ = feedback._endpoint()
    assert host == expected


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({"results": {}}, "unconfirmed (no result for the event)"),
        (ValueError("not json"), "unconfirmed (unreadable response)"),
    ],
)
def test_send_reports_an_event_capture_did_not_confirm(isolated_config: None, reply: object, expected: str) -> None:
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        if isinstance(reply, Exception):
            post.return_value.json.side_effect = reply
        else:
            post.return_value.json.return_value = reply
        ok, err = feedback._send("reset was slow", None, {})

    assert not ok
    assert err == f"capture did not store it: {expected}"


def test_send_masks_control_characters_in_the_capture_reply(isolated_config: None) -> None:
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.side_effect = lambda: {
            "results": {
                post.call_args.kwargs["json"]["batch"][0]["uuid"]: {"result": "drop", "details": "x\x1b[2J\nok"}
            }
        }
        ok, err = feedback._send("reset was slow", None, {})

    assert not ok
    assert err == "capture did not store it: drop (x?[2J?ok)"


def test_send_masks_control_characters_in_an_http_error(isolated_config: None) -> None:
    error = requests.HTTPError("502 Server Error: bad\x1b]52;c;clip\x07 for url: https://us.i.posthog.com/")
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.side_effect = error
        ok, err = feedback._send("reset was slow", None, {})

    assert not ok
    assert err == "502 Server Error: bad?]52;c;clip? for url: https://us.i.posthog.com/"


def test_send_does_not_follow_redirects(isolated_config: None) -> None:
    with patch("hogli.telemetry.requests.post") as post:
        post.return_value.raise_for_status.return_value = None
        post.return_value.json.return_value = {"results": {}}
        feedback._send("reset was slow", None, {})

    assert post.call_args.kwargs["allow_redirects"] is False
