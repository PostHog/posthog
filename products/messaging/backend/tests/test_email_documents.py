from typing import Any

from unittest.mock import patch

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework import serializers

from products.messaging.backend.facade.testing import EMAIL_DOCUMENT_RENDERER, fake_render_email_document
from products.messaging.backend.services.document_operations import apply_document_operations
from products.messaging.backend.services.email_documents import edit_document_email, render_document_email


def _paragraph(text: str) -> dict[str, Any]:
    return {"type": "paragraph", "content": [{"type": "text", "text": text}]}


DOC: dict[str, Any] = {
    "type": "doc",
    "attrs": {"page": {"bodyWidth": 600}},
    "content": [
        _paragraph("first"),
        {"type": "emailColumns", "content": [{"type": "emailColumn", "content": [_paragraph("left")]}]},
        {"type": "emailButton", "attrs": {"href": "https://example.com", "emailStyle": {"color": "#fff"}}},
    ],
}


def _stored_email(doc: dict[str, Any]) -> dict[str, Any]:
    rendered = fake_render_email_document(doc)
    return {"html": rendered.html, "text": rendered.text, "design": rendered.design}


@patch(EMAIL_DOCUMENT_RENDERER, side_effect=fake_render_email_document)
class TestEmailDocuments(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "insert_appends",
                [{"op": "insert_node", "path": [3], "node": _paragraph("last")}],
                [3],
                _paragraph("last"),
            ),
            (
                "replace_nested",
                [{"op": "replace_node", "path": [1, 0, 0], "node": _paragraph("x")}],
                [1, 0, 0],
                _paragraph("x"),
            ),
            (
                "paths_read_after_earlier_ops",
                [{"op": "remove_node", "path": [0]}, {"op": "replace_node", "path": [0], "node": _paragraph("y")}],
                [0],
                _paragraph("y"),
            ),
            (
                "attrs_merge_and_null_deletes",
                [{"op": "update_node_attrs", "path": [2], "patch": {"href": None, "emailStyle": {"fontSize": 18}}}],
                [2],
                {"type": "emailButton", "attrs": {"emailStyle": {"color": "#fff", "fontSize": 18}}},
            ),
        ]
    )
    def test_document_operations(self, _renderer, _name, operations, path, expected) -> None:
        node: Any = apply_document_operations(DOC, operations)
        for index in path:
            node = node["content"][index]
        assert node == expected

    @parameterized.expand([("page_style",), ("null_attrs",)])
    def test_update_page_merges_into_page_style(self, _renderer, case) -> None:
        doc = DOC if case == "page_style" else {**DOC, "attrs": None}
        edited = apply_document_operations(doc, [{"op": "update_page", "patch": {"bodyWidth": 480, "fontSize": 15}}])
        assert edited["attrs"]["page"] == {"bodyWidth": 480, "fontSize": 15}

    @parameterized.expand(
        [
            *[(f"missing_{path}", [{"op": "remove_node", "path": path}]) for path in ([3], [2, 0], [1, 0, 5], [9, 0])],
            (
                "attrs_of_a_non_node",
                [
                    {"op": "replace_node", "path": [0], "node": {"type": "paragraph", "content": [None]}},
                    {"op": "update_node_attrs", "path": [0, 0], "patch": {"x": 1}},
                ],
            ),
            ("too_large_node", [{"op": "insert_node", "path": [0], "node": _paragraph("x" * 250_000)}]),
            (
                "too_large_patch_beside_a_small_node",
                [
                    {"op": "update_page", "node": {"type": "paragraph"}, "patch": {"fontFamily": "x" * 250_000}},
                    {"op": "update_page", "patch": {"fontFamily": "Arial"}},
                ],
            ),
        ]
    )
    def test_operation_that_does_not_apply_is_refused(self, _renderer, _name, operations) -> None:
        with self.assertRaises(serializers.ValidationError):
            apply_document_operations(DOC, operations)

    def test_document_without_html_is_rendered(self, _renderer) -> None:
        email: dict[str, Any] = {"subject": "Hi", "design": {"emailDocument": {"doc": DOC}}}

        assert render_document_email(email, None, error_key="design", team_id=1)

        rendered = fake_render_email_document(DOC)
        assert (email["html"], email["text"], email["design"]) == (rendered.html, rendered.text, rendered.design)

    @parameterized.expand([("document", True), ("plain_text_marker", False)])
    def test_a_document_too_deep_to_copy_is_refused_even_next_to_html(self, _renderer, _name, document) -> None:
        node: dict[str, Any] = _paragraph("deep")
        for _ in range(40):
            node = {"type": "blockquote", "content": [node]}
        doc = {**DOC, "content": [node]} if document else {"attrs": {"ownPlainText": True, "extra": node}}
        email = {"html": "<p>saved by the editor</p>", "design": {"emailDocument": {"doc": doc}}}

        with self.assertRaises(serializers.ValidationError):
            render_document_email(email, None, error_key="design", team_id=1)

    def test_own_plain_text_is_kept(self, _renderer) -> None:
        doc = {**DOC, "attrs": {**DOC["attrs"], "ownPlainText": True}}
        email: dict[str, Any] = {"text": "Mine", "design": {"emailDocument": {"doc": doc}}}

        render_document_email(email, None, error_key="design", team_id=1)

        assert email["text"] == "Mine"

    @parameterized.expand(
        [
            ("whole_stored_design_sent_back", lambda stored: stored["design"]),
            ("only_the_document_sent_back", lambda stored: {"emailDocument": {"doc": DOC}}),
        ]
    )
    def test_unchanged_document_keeps_the_stored_email(self, _renderer, _name, sent_design) -> None:
        stored = {**_stored_email(DOC), "text": "stored text"}
        email: dict[str, Any] = {"subject": "New subject", "design": sent_design(stored)}

        assert render_document_email(email, stored, error_key="design", team_id=1)

        assert (email["html"], email["text"], email["design"]) == (stored["html"], "stored text", stored["design"])

    def test_unchanged_document_keeps_the_stored_text_unless_it_is_the_persons_own(self, _renderer) -> None:
        stored = {**_stored_email(DOC), "text": "stored text"}
        email: dict[str, Any] = {"text": "new text", "design": {"emailDocument": {"doc": DOC}}}

        render_document_email(email, stored, error_key="design", team_id=1)

        assert email["text"] == "stored text"

    def test_unchanged_document_of_a_plain_text_email_stays_plain_text(self, _renderer) -> None:
        stored = {**_stored_email(DOC), "html": "", "text": "Mine"}
        email: dict[str, Any] = {"design": {"emailDocument": {"doc": DOC}}}

        render_document_email(email, stored, error_key="design", team_id=1)

        assert (email["html"], email["text"]) == ("", "Mine")

    @parameterized.expand(
        [
            ("html_sent", {"html": "<p>mine</p>", "design": {"emailDocument": {"doc": DOC}}}, None),
            (
                "plain_text_email_from_the_editor",
                {"html": "", "text": "Mine", "design": {"emailDocument": {"doc": DOC}}},
                {"html": "<p>stored</p>", "design": {"emailDocument": {"doc": DOC}}},
            ),
            ("no_document", {"design": {"body": {"rows": []}}}, None),
            (
                "own_plain_text_marker_left_by_an_old_editor_edit",
                {"design": {"body": {"rows": []}, "emailDocument": {"doc": {"attrs": {"ownPlainText": True}}}}},
                None,
            ),
            (
                "old_editor_design_edited_next_to_the_stored_document",
                {"design": {"body": {"rows": ["edited"]}, "emailDocument": {"doc": DOC}}},
                {"html": "<p>stored</p>", "design": {"body": {"rows": []}, "emailDocument": {"doc": DOC}}},
            ),
        ]
    )
    def test_left_to_the_other_save_paths(self, _renderer, _name, email, stored) -> None:
        before = dict(email)
        assert not render_document_email(email, stored, error_key="design", team_id=1)
        assert email == before

    def test_old_editor_operations_are_left_to_the_old_editor(self, _renderer) -> None:
        assert edit_document_email(_stored_email(DOC), [{"op": "remove_row", "id": "r"}], team_id=1) is None

    def test_mixed_operations_are_refused(self, _renderer) -> None:
        operations: list[dict[str, Any]] = [{"op": "remove_node", "path": [0]}, {"op": "remove_row", "id": "r"}]
        with self.assertRaises(serializers.ValidationError):
            edit_document_email(_stored_email(DOC), operations, team_id=1)

    @parameterized.expand([("stale", "<p>changed by the old editor</p>"), ("plain_text_only", "")])
    def test_editing_a_document_that_is_not_sent_is_refused(self, _renderer, _name, html) -> None:
        rendered = fake_render_email_document(DOC)
        email = {"html": html, "design": rendered.design}

        with self.assertRaises(serializers.ValidationError):
            edit_document_email(email, [{"op": "remove_node", "path": [0]}], team_id=1)

    def test_document_edit_renders_the_edited_document(self, _renderer) -> None:
        edited = edit_document_email(_stored_email(DOC), [{"op": "remove_node", "path": [0]}], team_id=1)

        assert edited is not None
        assert edited.design["emailDocument"]["doc"]["content"] == DOC["content"][1:]
        assert edited.html == edited.design["emailDocument"]["html"]
