import re
import json
import random

from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from products.ai_observability.backend.sample_traces import (
    SAMPLE_TRACES_DIR,
    SampleEvent,
    SampleTraces,
    remap_ids,
    seed,
)


class TestSampleTraceFixtures(SimpleTestCase):
    def test_units_reference_existing_units_and_media(self) -> None:
        unit_ids = {p.stem for p in (SAMPLE_TRACES_DIR / "units").glob("*.json")}
        media = {p.name for p in (SAMPLE_TRACES_DIR / "media").iterdir()}
        sets = json.loads((SAMPLE_TRACES_DIR / "sets.json").read_text())
        referenced_units = {uid for name, members in sets.items() if not name.startswith("_") for uid in members}
        text = "".join(p.read_text() for p in (SAMPLE_TRACES_DIR / "units").glob("*.json"))
        referenced_media = set(re.findall(r"⟦media:([^⟧]+)⟧", text)) | set(
            re.findall(r"https://media\.example\.com/([^\"\s]+)", text)
        )

        self.assertEqual(referenced_units - unit_ids, set())
        self.assertEqual(referenced_media - media, set())

    def test_only_selection_ignores_blank_entries(self) -> None:
        samples = SampleTraces()

        self.assertEqual(samples.unit_ids(only=["claude_code_plugin_session", " "]), ["claude_code_plugin_session"])
        with self.assertRaises(ValueError):
            samples.unit_ids(only=["", " "])


class TestRemapIds(SimpleTestCase):
    def test_remap_keeps_trace_span_session_and_evaluation_links(self) -> None:
        trace_id, span_id, session_id, generation_uuid = (
            "0198a7c2-0000-7000-8000-000000000001",
            "5543ef630ba66283",
            "conv-42",
            "0198a7c2-0000-7000-8000-000000000002",
        )
        events: list[SampleEvent] = [
            {
                "event": "$ai_trace",
                "offset_ms": 0,
                "distinct_id": "user-1",
                "properties": {"$ai_trace_id": trace_id, "$ai_session_id": session_id},
            },
            {
                "event": "$ai_span",
                "offset_ms": 5,
                "distinct_id": "user-1",
                "properties": {
                    "$ai_trace_id": trace_id,
                    "$ai_span_id": span_id,
                    "$ai_parent_id": trace_id,
                    "$ai_session_id": session_id,
                },
            },
            {
                "event": "$ai_generation",
                "uuid": generation_uuid,
                "offset_ms": 9,
                "distinct_id": "user-1",
                "properties": {
                    "$ai_trace_id": trace_id,
                    "$ai_parent_id": span_id,
                    "$ai_input": [{"role": "user", "content": f"see {trace_id}"}],
                },
            },
            {
                "event": "$ai_evaluation",
                "offset_ms": 12,
                "distinct_id": "user-1",
                "properties": {"$ai_trace_id": trace_id, "$ai_target_event_id": generation_uuid},
            },
        ]

        remapped = remap_ids(events, random.Random(7))
        trace, span, generation, evaluation = (e["properties"] for e in remapped)

        self.assertNotEqual(trace["$ai_trace_id"], trace_id)
        self.assertNotEqual(span["$ai_span_id"], span_id)
        self.assertNotEqual(trace["$ai_session_id"], session_id)
        self.assertEqual(
            {span["$ai_trace_id"], generation["$ai_trace_id"], span["$ai_parent_id"]}, {trace["$ai_trace_id"]}
        )
        self.assertEqual(generation["$ai_parent_id"], span["$ai_span_id"])
        self.assertEqual(span["$ai_session_id"], trace["$ai_session_id"])
        self.assertEqual(generation["$ai_input"], [{"role": "user", "content": f"see {trace['$ai_trace_id']}"}])
        self.assertNotEqual(remapped[2].get("uuid"), generation_uuid)
        self.assertEqual(evaluation["$ai_target_event_id"], remapped[2].get("uuid"))


class TestSeed(SimpleTestCase):
    def _seed(self, results_for) -> MagicMock:
        def answer(url, json, headers, timeout):
            response = MagicMock(status_code=200)
            response.json.return_value = {"results": {e["uuid"]: results_for(e) for e in json["batch"]}}
            return response

        samples = SampleTraces()
        unit = samples.unit_ids("core", None)[0]
        with patch("products.ai_observability.backend.sample_traces.requests.post", side_effect=answer) as post:
            seed("phc_test", "http://localhost:8010", [unit], days=1, samples=samples)
        return post

    def test_posts_each_chunk_as_a_capture_v1_ai_batch(self) -> None:
        post = self._seed(lambda event: {"result": "ok"})

        url = post.call_args.args[0]
        headers = post.call_args.kwargs["headers"]
        body = post.call_args.kwargs["json"]
        assert url == "http://localhost:8010/i/v1/ai/events"
        assert headers["Authorization"] == "Bearer phc_test"
        assert headers["PostHog-Attempt"] == "1" and headers["PostHog-Sdk-Info"] == "posthog-sample-traces/1.0"
        assert body["created_at"] == headers["PostHog-Request-Timestamp"]
        assert body["batch"] and all(e["event"].startswith("$ai_") and e["uuid"] for e in body["batch"])

    def test_raises_when_capture_does_not_store_an_event(self) -> None:
        with self.assertRaisesRegex(RuntimeError, r"did not store 1 of \d+ events: \['drop \(invalid_options\)'\]"):
            dropped: list[str] = []

            def results_for(event):
                if dropped:
                    return {"result": "ok"}
                dropped.append(event["uuid"])
                return {"result": "drop", "details": "invalid_options"}

            self._seed(results_for)

    def test_raises_when_capture_does_not_answer_for_an_event(self) -> None:
        with self.assertRaisesRegex(
            RuntimeError, r"did not store \d+ of \d+ events: \['unconfirmed \(no result for the event\)'\]"
        ):
            self._seed(lambda event: None)
