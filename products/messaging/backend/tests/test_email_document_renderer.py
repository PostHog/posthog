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
        ]
    )
    def test_failures(self, _name, code, error) -> None:
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", _renderer_printing(code)):
            with self.assertRaises(error):
                render_email_document(DOC)

    def test_a_missing_renderer_is_a_render_error(self) -> None:
        with patch("products.messaging.backend.email_document.RENDERER_COMMAND", ["/nonexistent/node"]):
            with self.assertRaises(EmailDocumentRenderError):
                render_email_document(DOC)
