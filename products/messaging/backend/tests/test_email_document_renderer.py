import os
import sys
import time
from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from products.messaging.backend.email_document import (
    _GLOBAL_RENDER_LIMIT,
    _PROJECT_RENDER_LIMIT,
    MAX_CONCURRENT_RENDERS,
    MAX_CONCURRENT_RENDERS_PER_PROJECT,
    document_size_problem,
    render_email_document,
)
from products.messaging.backend.facade.contracts import (
    EmailDocumentRenderBusy,
    EmailDocumentRenderError,
    InvalidEmailDocument,
)

DOC = {"type": "doc", "content": [{"type": "paragraph"}]}


def _renderer_printing(code: str) -> list[str]:
    """A stand-in renderer that reads stdin like the node bundle and runs `code`."""
    return [sys.executable, "-I", "-c", f"import sys, json; sys.stdin.read(); {code}"]


class TestEmailDocumentRenderer(SimpleTestCase):
    @override_settings(SITE_URL="https://posthog.example.com")
    def test_renders_what_the_renderer_prints_for_this_instance(self) -> None:
        code = (
            "request = json.loads(sys.stdin.read()); "
            'print(json.dumps({"html": request["siteUrl"], "text": "a", "design": {"emailDocument": {}}}))'
        )
        with patch(
            "products.messaging.backend.email_document.RENDERER_COMMAND",
            [sys.executable, "-I", "-c", f"import sys, json; {code}"],
        ):
            rendered = render_email_document(DOC, team_id=1)

        assert (rendered.html, rendered.text, rendered.design) == (
            "https://posthog.example.com",
            "a",
            {"emailDocument": {}},
        )

    @parameterized.expand(
        [
            (
                "problems",
                'print(json.dumps({"problems": ["doc.content[0] has type \\"video\\""]}))',
                InvalidEmailDocument,
            ),
            ("nothing_to_send", 'print(json.dumps({"html": "", "text": "", "design": None}))', InvalidEmailDocument),
            ("crash", 'sys.stderr.write("TypeError: boom"); sys.exit(1)', EmailDocumentRenderError),
            ("not_json", 'print("Segmentation fault")', EmailDocumentRenderError),
            ("not_an_object", "print(json.dumps([1]))", EmailDocumentRenderError),
            (
                "renders_too_large",
                'print(json.dumps({"html": "x" * 5_000_001, "text": "", "design": {"emailDocument": {}}}))',
                InvalidEmailDocument,
            ),
        ]
    )
    def test_failures(self, _name, code, error) -> None:
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing(code)):
            with self.assertRaises(error):
                render_email_document(DOC, team_id=1)

    @parameterized.expand(
        [
            ("too_deep", 70, "x", False),
            ("too_deep_after_a_null", 70, "x", True),
            ("too_large", 0, "{" * 250_000, False),
        ]
    )
    def test_oversized_documents_are_refused_without_rendering(self, _name, depth, text, after_null) -> None:
        node: Any = {"type": "text", "text": text}
        for _ in range(depth):
            node = {"type": "blockquote", "content": [node]}
        doc = {"type": "doc", "content": [None, node] if after_null else [node]}
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing("sys.exit(1)")):
            with self.assertRaises(InvalidEmailDocument):
                render_email_document(doc, team_id=1)

    def test_a_long_page_style_is_refused_without_rendering(self) -> None:
        doc = {"type": "doc", "attrs": {"page": {"fontFamily": "a" * 600}}, "content": [{"type": "paragraph"}]}
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing("sys.exit(1)")):
            with self.assertRaises(InvalidEmailDocument):
                render_email_document(doc, team_id=1)

    def test_a_document_with_too_many_parts_is_refused(self) -> None:
        doc = {"type": "doc", "content": [{} for _ in range(25_000)]}

        assert document_size_problem(doc, check_size=False) is not None

    def test_a_renderer_that_stops_reading_is_stopped_at_the_deadline(self) -> None:
        with (
            patch("products.messaging.backend.email_document.RENDER_TIMEOUT_SECONDS", 1),
            patch(
                "products.messaging.backend.email_document.RENDERER_COMMAND",
                [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
            ),
        ):
            started = time.monotonic()
            with self.assertRaises(EmailDocumentRenderError):
                render_email_document({"type": "doc", "content": [{"type": "text", "text": "x" * 90_000}]}, team_id=1)

        assert time.monotonic() - started < 10

    def test_the_renderer_gets_none_of_the_apps_environment(self) -> None:
        code = 'print(json.dumps({"html": ",".join(sorted(os.environ)), "text": "", "design": {"emailDocument": {}}}))'
        with (
            patch.dict(os.environ, {"EMAIL_DOCUMENT_TEST_SECRET": "x"}),
            patch(
                "products.messaging.backend.email_document.RENDERER_COMMAND",
                _renderer_printing(f"import os; {code}"),
            ),
        ):
            rendered = render_email_document(DOC, team_id=1)

        assert "EMAIL_DOCUMENT_TEST_SECRET" not in rendered.html.split(",")

    def test_a_render_error_leaves_out_what_the_renderer_printed(self) -> None:
        code = 'sys.stderr.write("draft text from the document"); sys.exit(3)'
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing(code)):
            with self.assertRaises(EmailDocumentRenderError) as raised:
                render_email_document(DOC, team_id=1)

        assert "draft text" not in str(raised.exception) and "3" in str(raised.exception)

    @parameterized.expand(
        [
            ("this_project_is_full", "email_document:render:per-project:1", MAX_CONCURRENT_RENDERS_PER_PROJECT, True),
            (
                "another_project_is_full",
                "email_document:render:per-project:2",
                MAX_CONCURRENT_RENDERS_PER_PROJECT,
                False,
            ),
            ("every_project_together_is_full", "email_document:render:all", MAX_CONCURRENT_RENDERS, True),
        ]
    )
    def test_renders_past_the_concurrency_limit_are_refused_without_starting_the_renderer(
        self, _name, key, running, refused
    ) -> None:
        redis = _PROJECT_RENDER_LIMIT.redis_client
        redis.zadd(key, {f"running-{i}": time.time() + 60 for i in range(running)})
        self.addCleanup(redis.delete, key)
        code = 'print(json.dumps({"html": "<p>a</p>", "text": "a", "design": {"emailDocument": {}}}))'
        with (
            patch.object(_PROJECT_RENDER_LIMIT, "retry_timeout", 0),
            patch.object(_GLOBAL_RENDER_LIMIT, "retry_timeout", 0),
            patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing(code)),
        ):
            if refused:
                with self.assertRaises(EmailDocumentRenderBusy):
                    render_email_document(DOC, team_id=1)
            else:
                assert render_email_document(DOC, team_id=1).html == "<p>a</p>"

        assert redis.zcard(key) == running
        assert redis.zcard("email_document:render:per-project:1") == (running if key.endswith(":1") else 0)

    def test_a_missing_renderer_is_a_render_error(self) -> None:
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", ["/nonexistent/node"]):
            with self.assertRaises(EmailDocumentRenderError):
                render_email_document(DOC, team_id=1)
