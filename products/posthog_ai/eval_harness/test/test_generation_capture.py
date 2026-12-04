import json
import http.client
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from products.posthog_ai.eval_harness.harness.generation_capture import GenerationCapture

GENERATION = {
    "event": "$ai_generation",
    "uuid": "0196f0a2-0000-7000-8000-000000000001",
    "distinct_id": "user-1",
    "timestamp": "2026-01-01T00:00:00.000000000Z",
    "properties": {
        "$ai_service_tier": "flex",
        "$ai_service_tier_requested": "flex",
        "$ai_cache_read_input_tokens": 1200,
        "task_run_id": "run-1",
        "$ai_input": [{"role": "user", "content": "x" * 50}],
        "$ai_output": "y",
        "$ai_output_choices": [{"role": "assistant", "content": "y"}],
        "$ai_tools": [{"name": "read"}],
    },
    "options": {},
}
KEPT_PROPERTIES = {
    "$ai_service_tier": "flex",
    "$ai_service_tier_requested": "flex",
    "$ai_cache_read_input_tokens": 1200,
    "task_run_id": "run-1",
}


def _batch(*events: object) -> bytes:
    return json.dumps(
        {"created_at": "2026-01-01T00:00:01.000000000Z", "capture_internal": True, "batch": events}
    ).encode()


def _post(capture: GenerationCapture, path: str, body: bytes) -> tuple[int, bytes]:
    url = urlsplit(capture.url)
    connection = http.client.HTTPConnection(url.hostname or "127.0.0.1", url.port, timeout=10)
    try:
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_records_each_v1_event_and_answers_with_capture_results(tmp_path: Path) -> None:
    second = {
        **GENERATION,
        "uuid": "0196f0a2-0000-7000-8000-000000000002",
        "options": {"process_person_profile": False},
    }
    capture = GenerationCapture(tmp_path / "run.generations.jsonl").start()
    try:
        status, body = _post(capture, "/i/v1/ai/events", _batch(GENERATION, second))
    finally:
        capture.stop()

    assert status == 200
    assert json.loads(body) == {"results": {GENERATION["uuid"]: {"result": "ok"}, second["uuid"]: {"result": "ok"}}}
    assert _records(capture.path) == [
        {**GENERATION, "properties": KEPT_PROPERTIES},
        {**second, "properties": KEPT_PROPERTIES},
    ]
    assert (capture.recorded, capture.rejected) == (2, 0)


@pytest.mark.parametrize(
    "path,body",
    [
        ("/i/v0/ai", b'--b\r\nContent-Disposition: form-data; name="event"\r\n\r\n{}\r\n--b--\r\n'),
        ("/i/v1/analytics/events", _batch(GENERATION)),
        ("/i/v1/ai/events", b"{not json"),
        ("/i/v1/ai/events", b"[]"),
        ("/i/v1/ai/events", json.dumps({"batch": []}).encode()),
        ("/i/v1/ai/events", json.dumps({"batch": {"event": "$ai_generation"}}).encode()),
        ("/i/v1/ai/events", _batch({k: v for k, v in GENERATION.items() if k != "uuid"})),
        ("/i/v1/ai/events", _batch({**GENERATION, "properties": "not an object"})),
        ("/i/v1/ai/events", _batch(GENERATION, "not an object")),
    ],
)
def test_rejects_requests_that_are_not_capture_v1_ai_batches(tmp_path: Path, path: str, body: bytes) -> None:
    capture = GenerationCapture(tmp_path / "run.generations.jsonl").start()
    try:
        status, _ = _post(capture, path, body)
    finally:
        capture.stop()

    assert status == 400
    assert capture.path.read_text() == ""
    assert (capture.recorded, capture.rejected) == (0, 1)
