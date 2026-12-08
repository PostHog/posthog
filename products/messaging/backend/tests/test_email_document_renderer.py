import os
import sys

from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from parameterized import parameterized

from products.messaging.backend.email_document import render_email_document
from products.messaging.backend.facade.contracts import EmailDocumentRenderError, InvalidEmailDocument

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
            rendered = render_email_document(DOC)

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
                render_email_document(DOC)

    @parameterized.expand(
        [
            ("too_deep", 70, "x"),
            ("too_large", 0, "{" * 250_000),
        ]
    )
    def test_oversized_documents_are_refused_without_rendering(self, _name, depth, text) -> None:
        node: dict = {"type": "text", "text": text}
        for _ in range(depth):
            node = {"type": "blockquote", "content": [node]}
        doc = {"type": "doc", "content": [node]}
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing("sys.exit(1)")):
            with self.assertRaises(InvalidEmailDocument):
                render_email_document(doc)

    def test_the_renderer_gets_none_of_the_apps_environment(self) -> None:
        code = 'print(json.dumps({"html": ",".join(sorted(os.environ)), "text": "", "design": {"emailDocument": {}}}))'
        with (
            patch.dict(os.environ, {"EMAIL_DOCUMENT_TEST_SECRET": "x"}),
            patch(
                "products.messaging.backend.email_document.RENDERER_COMMAND",
                _renderer_printing(f"import os; {code}"),
            ),
        ):
            rendered = render_email_document(DOC)

        assert "EMAIL_DOCUMENT_TEST_SECRET" not in rendered.html.split(",")

    def test_a_render_error_leaves_out_what_the_renderer_printed(self) -> None:
        code = 'sys.stderr.write("draft text from the document"); sys.exit(3)'
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing(code)):
            with self.assertRaises(EmailDocumentRenderError) as raised:
                render_email_document(DOC)

        assert "draft text" not in str(raised.exception) and "3" in str(raised.exception)

    def test_a_missing_renderer_is_a_render_error(self) -> None:
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", ["/nonexistent/node"]):
            with self.assertRaises(EmailDocumentRenderError):
                render_email_document(DOC)
