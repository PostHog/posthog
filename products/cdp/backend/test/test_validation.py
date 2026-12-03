import json
import threading
import http.server
from copy import deepcopy
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast

import pytest
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, QueryMatchingTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import requests
from parameterized import parameterized
from prometheus_client import REGISTRY
from rest_framework.exceptions import ValidationError
from structlog.testing import capture_logs

from posthog.hogql import ast

from posthog.models.integration import ANY, WAREHOUSE_SOURCE_TYPE_CONFIG_KEY, Integration

from products.cdp.backend.filters import RUNTIME_CONTRACT
from products.cdp.backend.test.liquid_validate_fake import (
    BROKEN_LIQUID,
    LIQUID_VALIDATE_KEY,
    broken_liquid_error,
    cdp_response,
    fake_liquid_validate_api,
    fake_monotonic_clock,
)
from products.cdp.backend.validation import (
    MAX_TASK_REPOSITORIES,
    FunctionInputsSerializer,
    HogFunctionFiltersSerializer,
    InputsSchemaItemSerializer,
    InputsSchemaSerializer,
    RecordAliasRewriter,
    build_html_wrap_design,
    compile_hog,
    generate_template_bytecode,
    liquid_template_errors,
    reject_new_non_email_senders,
    reserved_functions_used,
)
from products.messaging.backend.facade.api import validate_design

from common.hogvm.python.operation import HOGQL_BYTECODE_VERSION


def validate_inputs(schema, inputs, function_type="destination", is_dwh_source=False, context_extra=None):
    serializer = FunctionInputsSerializer(
        data={
            "inputs_schema": schema,
            "inputs": inputs,
        },
        context={"function_type": function_type, "is_dwh_source": is_dwh_source, **(context_extra or {})},
    )
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data["inputs"]


def validate_inputs_schema(data):
    serializer = InputsSchemaItemSerializer(data=data, many=True)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def create_example_inputs_schema():
    return [
        {"key": "url", "type": "string", "label": "Webhook URL", "required": True},
        {"key": "payload", "type": "json", "label": "JSON Payload", "required": True},
        {
            "key": "method",
            "type": "choice",
            "label": "HTTP Method",
            "choices": [
                {"label": "POST", "value": "POST"},
                {"label": "PUT", "value": "PUT"},
                {"label": "PATCH", "value": "PATCH"},
                {"label": "GET", "value": "GET"},
            ],
            "required": True,
        },
        {"key": "headers", "type": "dictionary", "label": "Headers", "required": False},
        {"key": "number", "type": "number", "label": "Number", "required": False},
    ]


def create_example_inputs():
    return {
        "url": {
            "value": "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
        },
        "method": {"value": "POST"},
        "headers": {
            "value": {"version": "v={event.properties.$lib_version}"},
        },
        "payload": {
            "value": {
                "event": "{event}",
                "groups": "{groups}",
                "nested": {"foo": "{event.url}"},
                "person": "{person}",
                "event_url": "{f'{event.url}-test'}",
            },
        },
        "number": {"value": 42},
    }


_UNLAYER_COLUMN_OPEN = (
    '<!--[if (mso)|(IE)]><table width="100%" cellpadding="0" cellspacing="0" border="0"><tr><td align="center"><![endif]-->'
    '<!--[if (!mso)&(!IE)]><!--><div style="height: 100%;"><!--<![endif]-->'
)
_UNLAYER_COLUMN_CLOSE = (
    "<!--[if (!mso)&(!IE)]><!--></div><!--<![endif]--><!--[if (mso)|(IE)]></td></tr></table><![endif]-->"
)


def _render_around(block_html: str) -> str:
    return (
        "<!DOCTYPE html><html><head><style>#u_body a { color: #00e; }</style></head>"
        '<body class="clean-body u_body"><!--[if mso]><table><tr><td><![endif]-->'
        '<table id="u_body"><tbody><tr><td><div class="u-row-container"><div class="u-row">'
        f"{block_html}"
        "</div></div></td></tr></tbody></table></body></html>"
    )


class TestHogFunctionValidation(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    filters_context: dict = {}

    def setUp(self):
        super().setUp()
        self.filters_context = {"function_type": "destination", "get_team": lambda: self.team}

    def test_validate_inputs_schema(self):
        inputs_schema = create_example_inputs_schema()
        assert validate_inputs_schema(inputs_schema) == [
            {
                "type": "string",
                "key": "url",
                "label": "Webhook URL",
                "required": True,
                "secret": False,
                "hidden": False,
            },
            {
                "type": "json",
                "key": "payload",
                "label": "JSON Payload",
                "required": True,
                "secret": False,
                "hidden": False,
            },
            {
                "type": "choice",
                "key": "method",
                "label": "HTTP Method",
                "choices": [
                    {"label": "POST", "value": "POST"},
                    {"label": "PUT", "value": "PUT"},
                    {"label": "PATCH", "value": "PATCH"},
                    {"label": "GET", "value": "GET"},
                ],
                "required": True,
                "secret": False,
                "hidden": False,
            },
            {
                "type": "dictionary",
                "key": "headers",
                "label": "Headers",
                "required": False,
                "secret": False,
                "hidden": False,
            },
            {
                "type": "number",
                "key": "number",
                "label": "Number",
                "required": False,
                "secret": False,
                "hidden": False,
            },
        ]

    @parameterized.expand(
        [("same", ["message", "message"]), ("whitespace", ["message", " message "]), ("coerced", [42, "42"])]
    )
    def test_duplicate_input_schema_keys_are_rejected(self, _name: str, keys: list[str | int]) -> None:
        with self.assertRaisesMessage(ValidationError, "Each input key must be unique"):
            InputsSchemaSerializer().run_validation([{"key": key, "type": "string"} for key in keys])

    @parameterized.expand([("boolean", False), ("string", "false"), ("zero", "0")])
    def test_false_secret_flags_do_not_restore_stored_values(self, _name: str, secret_flag: bool | str) -> None:
        assert (
            validate_inputs(
                [{"key": "credential", "type": "string", "secret": secret_flag}],
                {},
                context_extra={"encrypted_inputs": {"credential": {"value": "example-private-value"}}},
            )
            == {}
        )

    def test_validate_inputs(self):
        inputs_schema = create_example_inputs_schema()
        inputs = create_example_inputs()
        assert json.loads(json.dumps(validate_inputs(inputs_schema, inputs))) == {
            "url": {
                "value": "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
                "bytecode_contract": RUNTIME_CONTRACT,
                "bytecode": [
                    "_H",
                    HOGQL_BYTECODE_VERSION,
                    32,
                    "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
                ],
                "order": 0,  # Now that we have ordering, url should have some order assigned
            },
            "payload": {
                "value": {
                    "event": "{event}",
                    "groups": "{groups}",
                    "nested": {"foo": "{event.url}"},
                    "person": "{person}",
                    "event_url": "{f'{event.url}-test'}",
                },
                "bytecode_contract": RUNTIME_CONTRACT,
                "bytecode": {
                    "event": ["_H", HOGQL_BYTECODE_VERSION, 32, "event", 1, 1],
                    "groups": ["_H", HOGQL_BYTECODE_VERSION, 32, "groups", 1, 1],
                    "nested": {"foo": ["_H", HOGQL_BYTECODE_VERSION, 32, "url", 32, "event", 1, 2]},
                    "person": ["_H", HOGQL_BYTECODE_VERSION, 32, "person", 1, 1],
                    "event_url": [
                        "_H",
                        HOGQL_BYTECODE_VERSION,
                        32,
                        "url",
                        32,
                        "event",
                        1,
                        2,
                        32,
                        "-test",
                        2,
                        "concat",
                        2,
                    ],
                },
                "order": 1,
            },
            "method": {
                "value": "POST",
                "order": 2,
            },
            "headers": {
                "value": {"version": "v={event.properties.$lib_version}"},
                "bytecode_contract": RUNTIME_CONTRACT,
                "bytecode": {
                    "version": [
                        "_H",
                        HOGQL_BYTECODE_VERSION,
                        32,
                        "v=",
                        32,
                        "$lib_version",
                        32,
                        "properties",
                        32,
                        "event",
                        1,
                        3,
                        2,
                        "concat",
                        2,
                    ]
                },
                "order": 3,
            },
            "number": {
                "value": 42,
                "order": 4,
            },
        }

    def test_omitted_required_input_falls_back_to_the_schema_default(self):
        schema = [
            {"key": "url", "type": "string", "label": "Webhook URL", "required": True},
            {"key": "method", "type": "string", "label": "HTTP Method", "required": True, "default": "POST"},
        ]

        inputs = validate_inputs(schema, {"url": {"value": "https://example.com"}})

        assert inputs["method"]["value"] == "POST"

    def test_explicitly_emptied_required_input_is_still_rejected(self):
        schema = [{"key": "method", "type": "string", "label": "HTTP Method", "required": True, "default": "POST"}]

        with pytest.raises(ValidationError) as e:
            validate_inputs(schema, {"method": {"value": ""}})

        assert "This field is required." in str(e.value)

    def test_validate_inputs_creates_bytecode_for_html(self):
        # NOTE: CSS block curly brackets must be escaped beforehand
        html_with_css = '<html>\n<head>\n<style type="text/css">\n  .css \\{\n    width: 500px !important;\n  }</style>\n</head>\n\n<body>\n    <p>Hi {person.properties.email}</p>\n</body>\n</html>'

        assert json.loads(
            json.dumps(
                validate_inputs(
                    [
                        {"key": "html", "type": "string", "label": "HTML", "required": True},
                    ],
                    {
                        "html": {"value": html_with_css},
                    },
                )
            )
        ) == {
            "html": {
                "bytecode_contract": RUNTIME_CONTRACT,
                "bytecode": [
                    "_H",
                    HOGQL_BYTECODE_VERSION,
                    32,
                    '<html>\n<head>\n<style type="text/css">\n  .css {\n    width: 500px !important;\n  }</style>\n</head>\n\n<body>\n    <p>Hi ',
                    32,
                    "email",
                    32,
                    "properties",
                    32,
                    "person",
                    1,
                    3,
                    32,
                    "</p>\n</body>\n</html>",
                    2,
                    "concat",
                    3,
                ],
                "value": '<html>\n<head>\n<style type="text/css">\n  .css \\{\n    width: 500px !important;\n  }</style>\n</head>\n\n<body>\n    <p>Hi {person.properties.email}</p>\n</body>\n</html>',
                "order": 0,
            },
        }

    # New tests for ordering
    def test_validate_inputs_with_dependencies_simple_chain(self):
        # Schema: A->B->C
        # A has no deps, B uses A, C uses B
        inputs_schema = [
            {"key": "A", "type": "string", "required": True},
            {"key": "C", "type": "string", "required": True},
            {"key": "B", "type": "string", "required": True},
        ]
        # Values: B depends on A, C depends on B
        # We'll use templates referencing inputs.A, inputs.B
        inputs = {
            "A": {"value": "A value"},
            "C": {"value": "{inputs.B} + C value"},
            "B": {"value": "{inputs.A} + B value"},
        }

        validated = validate_inputs(inputs_schema, inputs)
        # Order should be A=0, B=1, C=2
        assert validated["A"]["order"] == 0
        assert validated["B"]["order"] == 1
        assert validated["C"]["order"] == 2

    def test_validate_inputs_with_multiple_dependencies(self):
        # Schema: W, X, Y, Z
        # Z depends on W and Y
        # Y depends on X
        # X depends on W
        # So order: W=0, X=1, Y=2, Z=3
        inputs_schema = [
            {"key": "X", "type": "string", "required": True},
            {"key": "W", "type": "string", "required": True},
            {"key": "Z", "type": "string", "required": True},
            {"key": "Y", "type": "string", "required": True},
        ]
        inputs = {
            "X": {"value": "{inputs.W}_x"},
            "W": {"value": "w"},
            "Z": {"value": "{inputs.W}{inputs.Y}_z"},  # depends on W and Y
            "Y": {"value": "{inputs.X}_y"},
        }

        validated = validate_inputs(inputs_schema, inputs)
        assert validated["W"]["order"] == 0
        assert validated["X"]["order"] == 1
        assert validated["Y"]["order"] == 2
        assert validated["Z"]["order"] == 3

    def test_validate_inputs_with_no_dependencies(self):
        # All inputs have no references. Any order is fine but all should start from 0 and increment.
        inputs_schema = [
            {"key": "one", "type": "string", "required": True},
            {"key": "two", "type": "string", "required": True},
            {"key": "three", "type": "string", "required": True},
        ]
        inputs = {
            "one": {"value": "1"},
            "two": {"value": "2"},
            "three": {"value": "3"},
        }

        validated = validate_inputs(inputs_schema, inputs)
        # Should just assign order in any stable manner (likely alphabetical since no deps):
        # Typically: one=0, two=1, three=2
        # The actual order might depend on dictionary ordering, but given code, it should be alphabetical keys since we topologically sort by dependencies.
        assert validated["one"]["order"] == 0
        assert validated["two"]["order"] == 1
        assert validated["three"]["order"] == 2

    def test_validate_inputs_with_circular_dependencies(self):
        # A depends on B, B depends on A -> should fail
        inputs_schema = [
            {"key": "A", "type": "string", "required": True},
            {"key": "B", "type": "string", "required": True},
        ]

        inputs = {
            "A": {"value": "{inputs.B} + A"},
            "B": {"value": "{inputs.A} + B"},
        }

        try:
            validate_inputs(inputs_schema, inputs)
            raise AssertionError("Expected circular dependency error")
        except Exception as e:
            assert "Circular dependency" in str(e)

    def test_validate_inputs_with_extraneous_dependencies(self):
        # A depends on a non-existing input X
        # This should ignore X since it's not defined.
        # So no error, but A has no real dependencies that matter.
        inputs_schema = [
            {"key": "A", "type": "string", "required": True},
        ]
        inputs = {
            "A": {"value": "{inputs.X} + A"},
        }

        validated = validate_inputs(inputs_schema, inputs)
        # Only A is present, so A=0
        assert validated["A"]["order"] == 0

    def test_validate_inputs_no_bytcode_if_not_hog(self):
        # A depends on a non-existing input X
        # This should ignore X since it's not defined.
        # So no error, but A has no real dependencies that matter.
        inputs_schema = [
            {"key": "A", "type": "string", "required": True, "templating": False},
        ]
        inputs = {
            "A": {"value": "{inputs.X} + A"},
        }

        validated = validate_inputs(inputs_schema, inputs)
        assert validated["A"].get("bytecode") is None
        assert validated["A"].get("transpiled") is None
        assert validated["A"].get("value") == "{inputs.X} + A"

    @parameterized.expand(
        [
            ("string_input", "string", "Hey {{ person.properties.name }}"),
            (
                "email_object_input",
                "native_email",
                {
                    "to": "{{ person.properties.email }}",
                    "from": "hi@posthog.com",
                    "subject": "Hello",
                    "html": "<p>hi</p>",
                },
            ),
        ]
    )
    def test_liquid_syntax_in_hog_templated_input_names_the_expected_syntax(self, _name, item_type, value):
        # Liquid-style {{ ... }} in a hog-templated field is the dominant authoring mistake
        # behind template errors, and the transpiler's own message ("Placeholders are not
        # allowed in this context") never names it - agents bisect blind on it. The error
        # must state the expected single-curly syntax and call out Liquid.
        inputs_schema = [{"key": "field", "type": item_type, "required": True}]
        inputs = {"field": {"value": value}}

        with pytest.raises(ValidationError) as ctx:
            validate_inputs(inputs_schema, inputs)
        message = str(ctx.value.detail)
        assert "{person.properties.email}" in message
        assert "Liquid" in message

    @parameterized.expand(
        [
            ("unclosed_brace", "Fix the { bug in checkout"),
            ("json_example", 'Reply with JSON like {"status": "ok"}'),
        ]
    )
    def test_literal_brace_in_hog_templated_input_says_how_to_escape_it(self, _name, value):
        inputs_schema = [{"key": "prompt", "type": "string", "required": True}]

        with pytest.raises(ValidationError) as ctx:
            validate_inputs(inputs_schema, {"prompt": {"value": value}})
        assert "To use a literal brace, type \\\\{ instead." in str(ctx.value.detail)

        escaped = value.replace("{", "\\{")
        assert validate_inputs(inputs_schema, {"prompt": {"value": escaped}})["prompt"]["value"] == escaped

    def test_liquid_templated_input_still_accepts_liquid_syntax(self):
        inputs_schema = [{"key": "field", "type": "string", "required": True, "templating": "liquid"}]
        inputs = {"field": {"value": "Hey {{ person.properties.name }}"}}

        validated = validate_inputs(inputs_schema, inputs)
        assert validated["field"]["value"] == "Hey {{ person.properties.name }}"

    @parameterized.expand([("email",), ("native_email",)])
    def test_html_only_email_value_gets_design_wrapping_the_html(self, item_type):
        inputs_schema = [{"key": "email", "type": item_type, "required": True, "templating": "liquid"}]
        html = "<html><body><p>Hello</p></body></html>"
        value = {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi", "html": html, "text": "Hello"}

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        result = validated["email"]["value"]
        assert result["html"] == html
        contents = result["design"]["body"]["rows"][0]["columns"][0]["contents"]
        assert len(contents) == 1
        assert contents[0]["type"] == "html"
        assert contents[0]["values"]["html"] == html
        assert validate_design(result["design"]) == []

    @parameterized.expand(
        [
            (
                "existing_design_untouched",
                {
                    "from": "hi@posthog.com",
                    "to": "a@b.com",
                    "subject": "hi",
                    "html": "<p>hi</p>",
                    "design": {"body": {"rows": []}},
                },
                {"body": {"rows": []}},
            ),
            (
                "text_only_email_gets_no_design",
                {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi", "text": "hi"},
                None,
            ),
        ]
    )
    def test_email_value_wrap_no_ops(self, _name, value, expected_design):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        assert validated["email"]["value"].get("design") == expected_design

    @parameterized.expand(
        [
            ("plain_html", "<p>Old copy</p>", "<p>New copy</p>"),
            ("copy_appended_to_the_block", "<p>Old copy</p>", "<p>Old copy</p><p>New footer</p>"),
            ("block_wrapped_in_new_markup", "<p>Old copy</p>", '<div style="padding: 8px"><p>Old copy</p></div>'),
            (
                "copy_appended_inside_its_unlayer_render",
                "<p>Old copy</p>",
                _render_around("<p>Old copy</p><p>P.S.</p>"),
            ),
            (
                "block_is_an_unlayer_page_that_got_a_footer",
                _render_around("<p>Page</p>"),
                f"<div>{_render_around('<p>Page</p>')}<p>Footer</p></div>",
            ),
            (
                "unrelated_body_class_is_not_the_unlayer_page",
                "<p>Old copy</p>",
                '<div class="menu_body"><p>Old copy</p></div>',
            ),
            (
                "image_added_inside_its_unlayer_render",
                "<p>Old copy</p>",
                _render_around('<p>Old copy</p><img src="https://example.com/offer.png">'),
            ),
            (
                "link_added_inside_its_unlayer_render",
                "<p>Old copy</p>",
                _render_around('<p>Old copy</p><a href="https://example.com"></a>'),
            ),
            ("unterminated_tags_around_the_block", "<p>Old copy</p>", "<p>Old copy</p>" + "<div u_body" * 1000),
            (
                "outlook_only_footer_added_beside_the_block",
                "<p>Old copy</p>",
                _render_around("<p>Old copy</p><!--[if mso]><p>New footer</p><![endif]-->"),
            ),
            (
                "non_outlook_footer_added_beside_the_block",
                "<p>Old copy</p>",
                _render_around("<p>Old copy</p><!--[if !mso]><!--><p>New footer</p><!--<![endif]-->"),
            ),
            (
                "full_render_replaced_by_another",
                '<html><body class="clean-body u_body"><p>Old copy</p></body></html>',
                '<html><body class="clean-body u_body"><p>New copy</p></body></html>',
            ),
        ]
    )
    def test_stale_html_wrap_design_is_rebuilt_from_new_html(self, _name, old_html, new_html):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {
            "from": "hi@posthog.com",
            "to": "a@b.com",
            "subject": "hi",
            "html": new_html,
            "design": build_html_wrap_design(old_html),
        }

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        assert validated["email"]["value"]["design"] == build_html_wrap_design(new_html)

    @parameterized.expand(
        [
            (
                "stale_wrap",
                build_html_wrap_design("<p>Old</p>"),
                {"version": 1, "doc": {"type": "doc"}},
                "<p>New</p>",
                True,
            ),
            (
                "current_wrap",
                build_html_wrap_design("<p>Same</p>"),
                {"version": 1, "doc": {"type": "doc"}},
                "<p>Same</p>",
                False,
            ),
            (
                "stale_old_editor_design",
                {"body": {"rows": [{"columns": [{"contents": [{"type": "text", "values": {"text": "<p>Old</p>"}}]}]}]}},
                {"version": 1, "doc": {"type": "doc"}, "html": "<p>Old</p>"},
                "<p>New</p>",
                True,
            ),
            (
                "current_old_editor_design",
                {
                    "body": {
                        "rows": [{"columns": [{"contents": [{"type": "text", "values": {"text": "<p>Same</p>"}}]}]}]
                    }
                },
                {"version": 1, "doc": {"type": "doc"}, "html": "<p>Same</p>"},
                "<p>Same</p>",
                False,
            ),
        ]
    )
    def test_email_document_stored_with_the_design(self, _name, design, document, html, replaced):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        stored = {**design, "emailDocument": document}
        value = {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi", "html": html, "design": stored}

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        assert validated["email"]["value"]["design"] == (build_html_wrap_design(html) if replaced else stored)

    def test_wrap_design_edited_in_the_visual_editor_is_kept(self):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        edited_design = build_html_wrap_design("<p>Inner block</p>")
        edited_design["body"]["values"] = {"backgroundColor": "#ffffff"}
        value = {
            "from": "hi@posthog.com",
            "to": "a@b.com",
            "subject": "hi",
            "html": '<html><body class="clean-body u_body"><p>Edited&nbsp;block</p></body></html>',
            "design": edited_design,
        }

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        assert validated["email"]["value"]["design"] == edited_design

    @parameterized.expand(
        [
            ("plain_render", _render_around("<p>Inner block</p>")),
            (
                "render_with_outlook_column_wrappers",
                _render_around(f"{_UNLAYER_COLUMN_OPEN}<p>Inner block</p>{_UNLAYER_COLUMN_CLOSE}"),
            ),
        ]
    )
    def test_wrap_design_kept_when_the_html_is_its_unlayer_render(self, _name, html):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        design = build_html_wrap_design("<p>Inner block</p>")
        value = {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi", "html": html, "design": design}

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})

        assert validated["email"]["value"]["design"] == build_html_wrap_design("<p>Inner block</p>")

    def test_html_only_email_wrap_is_deterministic(self):
        # Callers resend the same html-only value on every save; a fresh design each time would
        # register as a content change in revision and draft-diff equality checks.
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi", "html": "<p>Hello</p>"}

        first = validate_inputs(inputs_schema, {"email": {"value": dict(value)}})["email"]["value"]["design"]
        second = validate_inputs(inputs_schema, {"email": {"value": dict(value)}})["email"]["value"]["design"]

        assert first == second

    @parameterized.expand(
        [
            (
                "single_missing_key_keeps_the_familiar_message",
                {"to": "a@b.com", "subject": "hi", "html": "<p>hi</p>"},
                "Missing value for 'from'.",
            ),
            (
                "multiple_missing_keys_reported_at_once",
                {"to": "a@b.com"},
                "Missing values for 'from', 'subject', either 'text' or 'html'.",
            ),
            (
                "body_alternatives_named_together",
                {"from": "hi@posthog.com", "to": "a@b.com", "subject": "hi"},
                "Missing value for either 'text' or 'html'.",
            ),
        ]
    )
    def test_email_input_reports_all_missing_keys_in_one_error(self, _name, value, expected):
        # Email objects are typically authored programmatically; raising on the first absent
        # key forces a validate round trip per key, so every missing key is named at once.
        inputs_schema = [{"key": "email", "type": "native_email", "required": True}]
        inputs = {"email": {"value": value}}

        with pytest.raises(ValidationError) as ctx:
            validate_inputs(inputs_schema, inputs)
        assert expected in str(ctx.value.detail)

    @parameterized.expand(
        [
            ("email_not_a_string", {"email": 123}, "Expected string value for 'from.email'."),
            (
                "both_not_strings",
                {"email": 123, "name": ["x"]},
                "Expected string values for 'from.email', 'from.name'.",
            ),
        ]
    )
    def test_email_from_overrides_must_be_strings(self, _name, overrides, expected):
        # A non-string override saves fine without this check and then fails every send in the
        # runtime's schema parse, so the shape error must surface at authoring time instead.
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {
            "from": {"integrationId": 1, **overrides},
            "to": "a@b.com",
            "subject": "hi",
            "text": "hi",
        }

        with pytest.raises(ValidationError) as ctx:
            validate_inputs(inputs_schema, {"email": {"value": value}})
        assert expected in str(ctx.value.detail)

    def test_email_from_overrides_accept_templated_strings(self):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {
            "from": {"integrationId": 1, "email": "{{ event.properties.sender_email }}", "name": "Community"},
            "to": "a@b.com",
            "subject": "hi",
            "text": "hi",
        }

        validated = validate_inputs(inputs_schema, {"email": {"value": value}})
        assert validated["email"]["value"]["from"] == {
            "integrationId": 1,
            "email": "{{ event.properties.sender_email }}",
            "name": "Community",
        }

    def test_email_sender_rotation_rejects_more_than_ten_senders(self):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {
            "from": {"integrationId": 1, "integrationIds": list(range(1, 12))},
            "to": "a@b.com",
            "subject": "hi",
            "text": "hi",
        }

        with pytest.raises(ValidationError) as ctx:
            validate_inputs(inputs_schema, {"email": {"value": value}})
        assert "At most 10 email senders are allowed." in str(ctx.value.detail)

    @parameterized.expand(
        [
            ("single_slack", "integration", "slack", None, None),
            ("multi_slack", "integration_multi", "slack", None, None),
            ("single_posthog_connection", "integration", "posthog", None, "PostHog connection"),
            ("multi_posthog_connection", "integration_multi", "posthog", None, "PostHog connection"),
            # Warehouse source rows are blocked by the marker, whatever their kind and auth type.
            ("single_warehouse_default_auth", "integration", "postgresql", None, "can't be used as a function input"),
            ("multi_warehouse_default_auth", "integration_multi", "postgresql", None, "can't be used"),
            ("warehouse_typed_in_auth", "integration", "stripe", "token", "can't be used as a function input"),
            ("warehouse_generated_kind", "integration", "ably", None, "can't be used as a function input"),
        ]
    )
    def test_integration_input_rejects_a_posthog_connection_or_warehouse_credentials(
        self, _name, item_type, kind, auth_type, expected_error
    ):
        config = (
            {} if expected_error in (None, "PostHog connection") else {WAREHOUSE_SOURCE_TYPE_CONFIG_KEY: "Postgres"}
        )
        if auth_type:
            config["auth_type"] = auth_type
        integration = Integration.objects._with_auth(ANY).create(
            team=self.team, kind=kind, config=config, created_by=self.user
        )
        value = integration.id if item_type == "integration" else [integration.id]
        inputs_schema = [{"key": "connection", "type": item_type, "integration": "slack", "required": True}]
        inputs = {"connection": {"value": value}}
        context_extra = {"get_team": lambda: self.team}

        if expected_error is None:
            assert validate_inputs(inputs_schema, inputs, context_extra=context_extra)["connection"]["value"] == value
        else:
            with pytest.raises(ValidationError) as ctx:
                validate_inputs(inputs_schema, inputs, context_extra=context_extra)
            assert expected_error in str(ctx.value.detail)

    def test_integration_input_allows_an_unmarked_row_of_a_warehouse_kind(self):
        integration = Integration.objects.create(team=self.team, kind="postgresql", config={"host": "db.example.com"})
        inputs_schema = [{"key": "connection", "type": "integration", "integration": "postgresql", "required": True}]
        inputs = {"connection": {"value": integration.id}}

        validated = validate_inputs(inputs_schema, inputs, context_extra={"get_team": lambda: self.team})

        assert validated["connection"]["value"] == integration.id

    def _create_email_integration(self, domain="posthog.com"):
        return Integration.objects.create(
            team=self.team,
            kind="email",
            config={"email": f"sender@{domain}", "name": "Sender", "domain": domain, "verified": True},
        )

    def _validate_email_from(self, from_value, existing_from=None, get_team=True, cache=None, live_from=None):
        inputs_schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]
        value = {"from": from_value, "to": "a@b.com", "subject": "hi", "text": "hi"}
        context_extra = {"existing_email_from": existing_from, "live_email_from": live_from}
        if get_team:
            context_extra["get_team"] = lambda: self.team
        if cache is not None:
            context_extra["email_integration_domain_cache"] = cache
        return validate_inputs(inputs_schema, {"email": {"value": value}}, context_extra=context_extra)

    @parameterized.expand(
        [
            ("off_domain", "sales@evil.com", 'is not on the verified domain "posthog.com"'),
            ("planted_placeholder", "default@example.com", 'is not on the verified domain "posthog.com"'),
            ("not_an_email", "not-an-email", "is not a valid email address"),
            ("address_list", "a@posthog.com, b@posthog.com", "is not a valid email address"),
            ("overlong_address", f"{'a' * 243}@posthog.com", "254 characters or fewer"),
        ]
    )
    def test_email_literal_sender_override_rejected_at_save(self, _name, address, expected):
        # A literal override that the runtime would refuse (or silently fall back from) must be
        # rejected when the workflow is saved, while the author can still act on it.
        integration = self._create_email_integration()

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from({"integrationId": integration.id, "email": address})
        assert expected in str(ctx.value.detail)

    @parameterized.expand(
        [
            ("on_domain", "community@posthog.com"),
            ("max_length", f"{'a' * 242}@posthog.com"),
            ("case_insensitive", "Community@PostHog.com"),
            ("liquid_template", "{{ event.properties.sender }}"),
            ("hog_template", "{event.properties.sender}"),
            ("empty_means_integration_default", ""),
        ]
    )
    def test_email_sender_override_accepted_at_save(self, _name, address):
        integration = self._create_email_integration()

        validated = self._validate_email_from({"integrationId": integration.id, "email": address})
        assert validated["email"]["value"]["from"]["email"] == address

    def test_email_sender_override_unchanged_stored_value_is_not_revalidated(self):
        # Workflows written before June 2026 carry a placeholder address the author never typed.
        # Re-saving one of them must not fail on that stored value; only a newly written address
        # is held to the domain rule. The stored placeholders are removed by a separate backfill.
        integration = self._create_email_integration()

        self._validate_email_from(
            {"integrationId": integration.id, "email": "default@example.com"},
            existing_from={"integrationId": integration.id, "email": "default@example.com"},
        )

    def test_email_sender_override_changed_value_is_validated(self):
        integration = self._create_email_integration()

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from(
                {"integrationId": integration.id, "email": "new@evil.com"},
                existing_from={"integrationId": integration.id, "email": "old@evil.com"},
            )
        assert 'is not on the verified domain "posthog.com"' in str(ctx.value.detail)

    def test_email_sender_override_kept_address_with_changed_sender_is_validated(self):
        # Selecting a different sender re-runs the domain check even when the address is kept.
        # Grandfathering on the address alone let a sender change save an off-domain pair that
        # silently falls back at send time - the failure this validation exists to surface.
        posthog_integration = self._create_email_integration("posthog.com")
        other_integration = self._create_email_integration("example.dev")

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from(
                {"integrationId": other_integration.id, "email": "community@posthog.com"},
                existing_from={"integrationId": posthog_integration.id, "email": "community@posthog.com"},
            )
        assert 'is not on the verified domain "example.dev"' in str(ctx.value.detail)

    def test_email_sender_override_added_rotation_sender_is_validated(self):
        # Adding a rotation sender keeps the stored address, so an address-only grandfather
        # would skip the multi-sender domain loop entirely.
        posthog_integration = self._create_email_integration("posthog.com")
        other_integration = self._create_email_integration("example.dev")

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from(
                {
                    "integrationId": posthog_integration.id,
                    "integrationIds": [posthog_integration.id, other_integration.id],
                    "email": "community@posthog.com",
                },
                existing_from={"integrationId": posthog_integration.id, "email": "community@posthog.com"},
            )
        assert 'is not on the verified domain "example.dev"' in str(ctx.value.detail)

    def test_email_sender_override_grandfathers_either_live_or_draft_value(self):
        # A raw-API live save is compared against both stored variants: an address unchanged
        # from the live value must not be blocked because a divergent draft exists.
        integration = self._create_email_integration()

        self._validate_email_from(
            {"integrationId": integration.id, "email": "legacy@evil.com"},
            existing_from=[
                {"integrationId": integration.id, "email": "legacy@evil.com"},
                {"integrationId": integration.id, "email": "draft@evil.com"},
            ],
        )

    def test_email_sender_domain_lookup_is_cached_per_save(self):
        # A drip sequence validates one action at a time, so each email step re-queries the
        # same sender row unless the domain lookup shares a request-scoped cache (mirrors
        # _message_template_cache).
        integration = self._create_email_integration()
        cache: dict = {}

        self._validate_email_from({"integrationId": integration.id, "email": "a@posthog.com"}, cache=cache)
        with self.assertNumQueries(0):
            self._validate_email_from({"integrationId": integration.id, "email": "b@posthog.com"}, cache=cache)

    def test_email_sender_override_must_be_on_every_rotation_domain(self):
        # Sender rotation picks one integration per send, so a literal address that is off-domain
        # for any of them would make a fraction of sends fall back to a different sender.
        posthog_integration = self._create_email_integration("posthog.com")
        other_integration = self._create_email_integration("example.dev")

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from(
                {
                    "integrationId": posthog_integration.id,
                    "integrationIds": [posthog_integration.id, other_integration.id],
                    "email": "community@posthog.com",
                }
            )
        assert 'is not on the verified domain "example.dev"' in str(ctx.value.detail)

    @parameterized.expand(
        [
            ("no_team_in_context", False, 1),
            ("unknown_integration", True, 999999),
        ]
    )
    def test_email_sender_override_skips_when_domain_is_unresolvable(self, _name, get_team, integration_id):
        # Internal re-saves run without a request (no get_team), and an integration id that does
        # not resolve has no domain to compare against. Both must not block the save; the runtime
        # still enforces the domain at send time.
        self._validate_email_from({"integrationId": integration_id, "email": "sales@evil.com"}, get_team=get_team)

    @parameterized.expand(
        [
            ("sandbox_sender", "email_sandbox", False),
            ("slack_row_in_rotation", "slack", True),
        ]
    )
    def test_email_sender_of_another_kind_rejected_at_save(self, _name: str, kind: str, in_rotation: bool) -> None:
        own_sender = self._create_email_integration()
        other_kind = Integration.objects.create(team=self.team, kind=kind, integration_id="not-an-email", config={})
        from_value = (
            {"integrationId": own_sender.id, "integrationIds": [own_sender.id, other_kind.id]}
            if in_rotation
            else {"integrationId": other_kind.id}
        )

        with pytest.raises(ValidationError) as ctx:
            self._validate_email_from(from_value)
        assert "This sender can't send email from a workflow" in str(ctx.value.detail)

    def test_email_sender_of_another_kind_already_stored_is_not_revalidated(self) -> None:
        sandbox_sender = Integration.objects.create(
            team=self.team, kind="email_sandbox", integration_id="posthog-managed-sandbox", config={}
        )

        validated = self._validate_email_from(
            {"integrationId": sandbox_sender.id}, live_from=[{"integrationId": sandbox_sender.id}]
        )

        assert validated["email"]["value"]["from"] == {"integrationId": sandbox_sender.id}

    @parameterized.expand([("inputs_list", ["unfinished"]), ("email_input_string", {"email": "unfinished"})])
    def test_draft_sender_check_leaves_malformed_inputs_to_the_serializer(self, _name: str, inputs: Any) -> None:
        schema = [{"key": "email", "type": "native_email", "required": True, "templating": "liquid"}]

        reject_new_non_email_senders(schema, inputs, {"get_team": lambda: self.team})

    @parameterized.expand(
        [
            ("person", "{person?.id}"),
            ("groups", "{groups.organization.id}"),
            ("source", "{source.name}"),
            ("multiple", "{person?.id} {groups.organization.id}"),
        ]
    )
    def test_validate_transformation_inputs_rejects_unavailable_global(self, _name: str, value: str):
        # Transformations only have access to project, event, and inputs at runtime
        # (HogTransformerService.createInvocationGlobals). Referencing other globals
        # must be caught at validation time so we don't crash the realtime ingestion
        # worker with a "Global variable not found" error from the Hog VM.
        inputs_schema = [{"key": "payload", "type": "string", "required": True}]
        inputs = {"payload": {"value": value}}

        with self.assertRaises(ValidationError) as ctx:
            validate_inputs(inputs_schema, inputs, function_type="transformation")

        assert "transformation" in str(ctx.exception).lower()

    def test_validate_transformation_inputs_allows_event_project_inputs(self):
        inputs_schema = [
            {"key": "first", "type": "string", "required": True},
            {"key": "second", "type": "string", "required": True},
        ]
        inputs = {
            "first": {"value": "hello {event.distinct_id} from {project.name}"},
            "second": {"value": "{inputs.first}!"},
        }

        validated = validate_inputs(inputs_schema, inputs, function_type="transformation")
        assert validated["first"]["bytecode"] is not None
        assert validated["second"]["bytecode"] is not None

    def test_filters_carry_a_stamp_only_beside_bytecode(self):
        # A client echoes stored filters back on save. The stamp it sends is ignored: bytecode filters
        # get the compiler's stamp, transpiled filters have no bytecode and get none.
        filters = {"events": [{"id": "$pageview", "type": "events"}], "bytecode_contract": "older"}
        compiled = HogFunctionFiltersSerializer(data=filters, context=self.filters_context)
        assert compiled.is_valid(), compiled.errors
        assert compiled.validated_data["bytecode_contract"] == RUNTIME_CONTRACT

        transpiled = HogFunctionFiltersSerializer(
            data=filters, context={**self.filters_context, "function_type": "site_destination"}
        )
        assert transpiled.is_valid(), transpiled.errors
        assert "bytecode" not in transpiled.validated_data
        assert "bytecode_contract" not in transpiled.validated_data

    def test_validate_inputs_stamps_compiled_templates_with_the_runtime_contract(self):
        # A hog template gets the stamp beside its bytecode. A liquid template has no bytecode and no
        # stamp, and a plain value compiles to nothing that could drift.
        inputs_schema = [
            {"key": "hog", "type": "string", "required": False},
            {"key": "liquid", "type": "string", "required": False},
            {"key": "body", "type": "json", "required": False},
        ]
        inputs = {
            "hog": {"value": "{event.uuid}", "bytecode_contract": "older"},
            "liquid": {"value": "{{ event.uuid }}", "templating": "liquid"},
            "body": {"value": {"id": "{event.uuid}", "kind": "x"}},
        }
        validated = validate_inputs(inputs_schema, inputs)
        assert validated["hog"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert validated["body"]["bytecode_contract"] == RUNTIME_CONTRACT
        assert "bytecode_contract" not in validated["liquid"]

    def test_validate_inputs_refuses_a_call_the_runtime_would_reject(self):
        # The stamp says "checked against this runtime", so a call with an argument count the runtime
        # refuses must not compile, or it would later read as a compiler bug instead of a typo.
        inputs_schema = [{"key": "amount", "type": "string", "required": False}]
        with pytest.raises(Exception) as ctx:
            validate_inputs(inputs_schema, {"amount": {"value": "{round(19.99, 2, 3)}"}})
        assert "round" in str(ctx.value) and "2" in str(ctx.value)

        validated = validate_inputs(inputs_schema, {"amount": {"value": "{round(19.99, 2)}"}})
        assert validated["amount"]["bytecode_contract"] == RUNTIME_CONTRACT

    def test_validate_transformation_inputs_allows_stl_and_runtime_functions(self):
        # STL functions (e.g. now) and transformation runtime helpers (e.g. geoipLookup)
        # are valid root identifiers because the Hog VM falls back to STL/runtime lookups
        # when a global isn't found.
        inputs_schema = [
            {"key": "ts", "type": "string", "required": True},
            {"key": "geo", "type": "string", "required": True},
            {"key": "ua", "type": "string", "required": True},
        ]
        inputs = {
            "ts": {"value": "{now()}"},
            "geo": {"value": "{geoipLookup(event.properties.$ip)}"},
            # A bare reference is the only form that reaches the runtime-helper list; an
            # inline call resolves as a function and never hits the global check.
            "ua": {"value": "{parseUserAgent}"},
        }

        validated = validate_inputs(inputs_schema, inputs, function_type="transformation")
        assert validated["ts"]["bytecode"] is not None
        assert validated["geo"]["bytecode"] is not None
        assert validated["ua"]["bytecode"] is not None

    def test_validate_inputs_with_secret_values(self):
        inputs_schema = [
            {"key": "secret_field", "type": "string", "required": True, "secret": True},
        ]

        existing_secret_inputs = {
            "secret_field": {"value": "EXISTING_SECRET_VALUE", "order": 1},
        }

        for inputs, expected_result in [
            (
                {
                    "secret_field": {},
                },
                {
                    "secret_field": {"value": "EXISTING_SECRET_VALUE"},
                },
            ),
            (
                {
                    "secret_field": {"value": "NEW_SECRET_VALUE"},
                },
                {
                    "secret_field": {"value": "NEW_SECRET_VALUE"},
                },
            ),
            (
                {
                    "secret_field": {"secret": True},
                },
                {
                    "secret_field": {"value": "EXISTING_SECRET_VALUE"},
                },
            ),
            # The UI sends the read-back mask as the value when a secret is left untouched. This
            # must keep the stored secret, not encrypt the mask over it.
            (
                {
                    "secret_field": {"value": "********", "secret": True},
                },
                {
                    "secret_field": {"value": "EXISTING_SECRET_VALUE"},
                },
            ),
        ]:
            serializer = FunctionInputsSerializer(
                data={
                    "inputs_schema": inputs_schema,
                    "inputs": inputs,
                },
                context={"function_type": "destination", "encrypted_inputs": existing_secret_inputs},
            )
            serializer.is_valid(raise_exception=True)
            validated = serializer.validated_data["inputs"]

            values_only = {k: {"value": v["value"]} for k, v in validated.items()}
            assert values_only == expected_result

    @parameterized.expand(
        [
            # Read-back mask flagged as secret, nothing stored to restore.
            ("string", {"value": "********", "secret": True}, {}),
            # Mask that lost its secret flag - the persistence guard must still refuse it.
            ("string", {"value": "********"}, {}),
            # A hidden header row whose stored entry is gone.
            (
                "dictionary",
                {"value": {"Authorization": "********"}},
                {"secret_field": {"value": {"X-Api-Key": "STORED"}}},
            ),
        ]
    )
    def test_masked_secret_without_stored_value_is_rejected(self, input_type, input_value, existing_secret_inputs):
        # The mask must never be encrypted as the real credential when there is nothing to restore.
        inputs_schema = [
            {"key": "secret_field", "type": input_type, "required": True, "secret": True},
        ]

        serializer = FunctionInputsSerializer(
            data={
                "inputs_schema": inputs_schema,
                "inputs": {"secret_field": input_value},
            },
            context={"function_type": "destination", "encrypted_inputs": existing_secret_inputs},
        )
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    @parameterized.expand(
        [
            (
                "untouched",
                {"Authorization": "********", "X-Api-Key": "********"},
                {"Authorization": "Bearer STORED", "X-Api-Key": "STORED KEY"},
            ),
            (
                "one_replaced",
                {"Authorization": "Bearer NEW", "X-Api-Key": "********"},
                {"Authorization": "Bearer NEW", "X-Api-Key": "STORED KEY"},
            ),
            (
                "one_removed_one_added",
                {"X-Api-Key": "********", "X-Other": "OTHER"},
                {"X-Api-Key": "STORED KEY", "X-Other": "OTHER"},
            ),
        ]
    )
    def test_secret_dictionary_restores_masked_entries(self, _name, sent, expected):
        serializer = FunctionInputsSerializer(
            data={
                "inputs_schema": [
                    {"key": "secret_headers", "type": "dictionary", "required": False, "secret": True},
                ],
                "inputs": {"secret_headers": {"value": sent}},
            },
            context={
                "function_type": "destination",
                "encrypted_inputs": {
                    "secret_headers": {
                        "value": {"Authorization": "Bearer STORED", "X-Api-Key": "STORED KEY"},
                        "templating": "liquid",
                    }
                },
            },
        )
        serializer.is_valid(raise_exception=True)
        assert serializer.validated_data["inputs"]["secret_headers"]["value"] == expected
        assert serializer.validated_data["inputs"]["secret_headers"]["templating"] == "liquid"

    def test_validate_filters_builds_bytecode(self):
        filters = {
            "properties": [{"key": "email", "value": ["test@posthog.com"], "operator": "exact", "type": "person"}],
            "events": [{"id": "$pageview", "type": "events", "name": "$pageview", "order": 0}],
        }

        serializer = HogFunctionFiltersSerializer(data=filters, context=self.filters_context)
        serializer.is_valid(raise_exception=True)
        value = json.loads(json.dumps(serializer.validated_data))
        assert value == {
            "bytecode_contract": RUNTIME_CONTRACT,
            "source": "events",
            "events": [{"id": "$pageview", "type": "events", "name": "$pageview", "order": 0}],
            "properties": [{"key": "email", "value": ["test@posthog.com"], "operator": "exact", "type": "person"}],
            "bytecode": [
                "_H",
                1,
                32,
                "test@posthog.com",
                32,
                "email",
                32,
                "properties",
                32,
                "person",
                1,
                3,
                11,
                32,
                "$pageview",
                32,
                "event",
                1,
                1,
                11,
                3,
                2,
            ],
        }

    # Behavioral filters compile to a ClickHouse subquery over events history, which neither
    # bytecode (per-event) nor transpiled JS (in-browser) filters can evaluate
    @parameterized.expand(
        [
            ("destination_global_properties", "destination", "properties"),
            ("site_destination_global_properties", "site_destination", "properties"),
            ("destination_event_properties", "destination", "event_properties"),
        ]
    )
    def test_validate_filters_rejects_behavioral_properties(self, _name, function_type, placement):
        behavioral_property = {
            "type": "behavioral",
            "value": "performed_event",
            "key": "$pageview",
            "event_type": "events",
            "time_value": 30,
            "time_interval": "day",
        }
        event = {"id": "$pageview", "type": "events", "name": "$pageview", "order": 0}
        if placement == "properties":
            filters = {"events": [event], "properties": [behavioral_property]}
        else:
            filters = {"events": [{**event, "properties": [behavioral_property]}]}

        serializer = HogFunctionFiltersSerializer(
            data=filters, context={**self.filters_context, "function_type": function_type}
        )
        assert not serializer.is_valid()
        assert "behavioral" in str(serializer.errors).lower()

    def test_validate_filters_person_updates_only_allows_properties(self):
        filters = {
            "source": "person-updates",
            "properties": [{"key": "email", "value": ["test@posthog.com"], "operator": "exact", "type": "person"}],
            "events": [{"id": "$pageview", "type": "events", "name": "$pageview", "order": 0}],
        }

        serializer = HogFunctionFiltersSerializer(data=filters, context=self.filters_context)
        serializer.is_valid(raise_exception=True)
        value = json.loads(json.dumps(serializer.validated_data))
        assert value == {
            "bytecode_contract": RUNTIME_CONTRACT,
            "source": "person-updates",
            "properties": [{"key": "email", "value": ["test@posthog.com"], "operator": "exact", "type": "person"}],
            "bytecode": ["_H", 1, 32, "test@posthog.com", 32, "email", 32, "properties", 32, "person", 1, 3, 11],
        }

    def test_internal_destination_filters_are_normalized_to_internal_events(self):
        serializer = HogFunctionFiltersSerializer(
            data={"events": [{"id": "$internal_event", "type": "events"}]},
            context={**self.filters_context, "function_type": "internal_destination"},
        )

        serializer.is_valid(raise_exception=True)

        assert serializer.validated_data["source"] == "internal-events"

    @parameterized.expand(
        [
            ("no_events", {"source": "internal-events"}),
            ("empty_event_id", {"source": "internal-events", "events": [{"id": "", "type": "events"}]}),
            (
                "actions",
                {
                    "source": "internal-events",
                    "events": [{"id": "$internal_event", "type": "events"}],
                    "actions": [{"id": "1", "type": "actions"}],
                },
            ),
            (
                "data_warehouse",
                {
                    "source": "internal-events",
                    "events": [{"id": "$internal_event", "type": "events"}],
                    "data_warehouse": [{"id": "1"}],
                },
            ),
        ]
    )
    def test_internal_event_filters_require_explicit_events(self, _name, filters):
        serializer = HogFunctionFiltersSerializer(data=filters, context=self.filters_context)

        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    def test_warehouse_row_filter_needs_its_table(self):
        # The row filter compiles against the entry's table name, so an entry without one never matches.
        row_filter = [{"key": "organization", "value": "acme", "operator": "exact", "type": "data_warehouse"}]
        serializer = HogFunctionFiltersSerializer(
            data={"source": "data-warehouse-table", "data_warehouse": [{"properties": row_filter}]},
            context=self.filters_context,
        )
        with self.assertRaises(ValidationError) as ctx:
            serializer.is_valid(raise_exception=True)
        assert "Pick a table" in str(ctx.exception)

        # The picker's placeholder entry is dropped on save; a filter on it must not vanish with it.
        serializer = HogFunctionFiltersSerializer(
            data={
                "source": "data-warehouse-table",
                "data_warehouse": [{"name": "Select a table", "table_name": "", "properties": row_filter}],
            },
            context=self.filters_context,
        )
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

        serializer = HogFunctionFiltersSerializer(
            data={
                "source": "data-warehouse-table",
                "data_warehouse": [{"table_name": "accounts", "properties": row_filter}],
            },
            context=self.filters_context,
        )
        assert serializer.is_valid(), serializer.errors

    @parameterized.expand(
        [
            ("valid_dotted", "{person.properties.email}", False),
            ("valid_bracket", "{person.properties['self-serve']}", False),
            ("hyphenated_single", "{person.properties.self-serve}", True),
            ("hyphenated_multi", "{event.properties.multi-word-name}", True),
            ("subtraction_with_spaces", "{event.properties.count - inputs.total}", False),
            ("subtraction_field_minus_field", "{event.properties.amount - event.properties.discount}", False),
        ]
    )
    def test_hyphenated_property_detection(self, _name, template, should_error):
        inputs_schema = [{"key": "msg", "type": "string", "required": True}]
        inputs = {"msg": {"value": template}}

        if should_error:
            with self.assertRaises(ValidationError) as ctx:
                validate_inputs(inputs_schema, inputs)
            error_msg = str(ctx.exception)
            assert "Hyphens are not supported" in error_msg
            assert "bracket notation" in error_msg
        else:
            validate_inputs(inputs_schema, inputs)

    @parameterized.expand(
        [
            ("simple", "{record.name}", "{event.properties.name}"),
            ("nested", "{record.address.city}", "{event.properties.address.city}"),
            ("bare", "{record}", "{event.properties}"),
            ("alongside_event", "{concat(record.id, event.event)}", "{concat(event.properties.id, event.event)}"),
            ("bracket", "{record['self-serve']}", "{event.properties['self-serve']}"),
        ]
    )
    def test_record_alias_rewritten_for_dwh_source(self, _name, template, equivalent):
        # With a warehouse source, `{record.x}` compiles identically to `{event.properties.x}`.
        rewritten = generate_template_bytecode(template, set(), function_type="destination", is_dwh_source=True)
        expected = generate_template_bytecode(equivalent, set(), function_type="destination", is_dwh_source=False)
        assert rewritten == expected

    def test_destination_templates_accept_lambda_locals_and_node_callables(self):
        for template in (
            "{arrayMap(a -> { let b := a return b }, [1])}",
            "{arrayMap(tryBase64Decode, event.properties.ids)}",
            "{lower(event.event)}",
            "{sortableSemver(event.properties.version)}",
            "{print(event.event)}",
        ):
            assert generate_template_bytecode(template, set(), function_type="destination"), template

    def test_template_globals_check_covers_every_function_type_and_input_shape(self):
        for function_type, template in (
            ("destination", {"headers": {"x-id": "{distinct_id}"}}),
            ("destination", ["ok", "{properties.foo}"]),
            ("source_webhook", "{distinct_id}"),
            ("internal_destination", "{timestamp}"),
            ("destination", "{variables.total}"),
        ):
            with self.assertRaises(Exception) as ctx:
                generate_template_bytecode(template, set(), function_type=function_type)
            assert "Variable not available in inputs" in str(ctx.exception), (function_type, template)

        for function_type, template in (
            ("source_webhook", "{request.body.distinct_id}"),
            ("destination", "{groups.company.properties.name}"),
            ("transformation", "{arrayMap(a -> a, [1])}"),
        ):
            assert generate_template_bytecode(template, set(), function_type=function_type), (function_type, template)
        assert generate_template_bytecode("{variables.total}", set(), function_type="destination", in_workflow=True)

    def test_destination_templates_refuse_a_python_only_callback(self):
        # max2 is in the Python standard library and not in the Node VM, so a template that passes it
        # as a callback fails on every event.
        with self.assertRaises(Exception) as ctx:
            generate_template_bytecode("{arrayMap(max2, [1, 2])}", set(), function_type="destination")
        assert "Variable not available in inputs: max2" in str(ctx.exception)

    @parameterized.expand(
        [
            ("unknown_everywhere", "{splitByChar(',', event.properties.domain)}", "splitByChar is not a function"),
            ("python_only", "{max2(1, 2)}", "max2 is not a function"),
            ("inside_a_branch", "{if(event.properties.x, intDiv(4, 2), 0)}", "intDiv is not a function"),
            ("wrong_argument_count", "{lower()}", "lower needs at least 1 argument(s), got 0"),
            ("core_async_function", "{fetch('https://example.com')}", "fetch is not a function"),
            ("product_async_function", "{postHogGetTicket('1')}", "postHogGetTicket is not a function"),
            (
                "method_call_on_a_value",
                "{person.properties.email.isNotNull() ? person.properties.email : 'none'}",
                "person.properties.email.isNotNull is a value, not a function",
            ),
        ]
    )
    def test_destination_templates_refuse_calls_the_node_vm_cannot_make(self, _name, template, message):
        with self.assertRaises(Exception) as ctx:
            generate_template_bytecode(template, set(), function_type="destination")
        assert message in str(ctx.exception)

    def test_destination_templates_skip_the_globals_check_when_the_function_stays_off(self):
        with self.assertRaises(Exception):
            generate_template_bytecode("{distinct_id}", set(), function_type="destination")
        assert generate_template_bytecode("{distinct_id}", set(), function_type="destination", validate_globals=False)

    def test_record_alias_not_rewritten_without_dwh_source(self):
        # Without a warehouse source there is no `record` global at run time, so it is refused like any other.
        with self.assertRaises(Exception) as ctx:
            generate_template_bytecode("{record.name}", set(), function_type="destination", is_dwh_source=False)
        assert "Variable not available in inputs: record" in str(ctx.exception)
        assert generate_template_bytecode("{record.name}", set(), function_type="destination", is_dwh_source=True)

    def test_record_alias_rewriter_only_touches_record_fields(self):
        # AST-level: a `record` field is rewritten; a non-record field and a same-named string
        # constant are structurally immune (the rewriter only visits ast.Field chains).
        record_field = ast.Field(chain=["record", "id"])
        other_field = ast.Field(chain=["event", "properties", "id"])
        literal = ast.Constant(value="record.name")
        node = ast.Call(name="concat", args=[record_field, other_field, literal])

        RecordAliasRewriter().visit(node)

        assert record_field.chain == ["event", "properties", "id"]
        assert other_field.chain == ["event", "properties", "id"]
        assert literal.value == "record.name"

    def test_record_alias_rewritten_through_inputs_serializer(self):
        inputs_schema = [{"key": "msg", "type": "string", "required": True}]
        inputs = {"msg": {"value": "{record.id}"}}
        validated = validate_inputs(inputs_schema, inputs, is_dwh_source=True)
        expected = generate_template_bytecode("{event.properties.id}", set())
        assert validated["msg"]["bytecode"] == expected

    def test_validate_boolean_input_with_bool_value(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": False}]
        inputs = {"opt_out": {"value": True}}
        validated = validate_inputs(inputs_schema, inputs)
        assert validated["opt_out"]["value"] is True

    def test_validate_boolean_input_with_false_value(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": False}]
        inputs = {"opt_out": {"value": False}}
        validated = validate_inputs(inputs_schema, inputs)
        # False is falsy so it skips transpilation, value should still be preserved
        assert validated["opt_out"]["value"] is False

    def test_validate_boolean_input_with_template_string(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": False}]
        inputs = {"opt_out": {"value": "{event.properties.opt_out}"}}
        validated = validate_inputs(inputs_schema, inputs)
        assert validated["opt_out"]["value"] == "{event.properties.opt_out}"
        assert "bytecode" in validated["opt_out"]

    def test_validate_boolean_input_rejects_invalid_type(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": True}]
        inputs = {"opt_out": {"value": 42}}
        with self.assertRaises(ValidationError) as ctx:
            validate_inputs(inputs_schema, inputs)
        assert "boolean or a template string" in str(ctx.exception)

    def test_validate_boolean_input_rejects_liquid_templating(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": False}]
        inputs = {"opt_out": {"value": "{{ event.properties.opt_out }}", "templating": "liquid"}}
        with self.assertRaises(ValidationError) as ctx:
            validate_inputs(inputs_schema, inputs)
        assert "Liquid templating is not supported for boolean fields" in str(ctx.exception)

    def test_validate_boolean_input_allows_hog_templating(self):
        inputs_schema = [{"key": "opt_out", "type": "boolean", "required": False}]
        inputs = {"opt_out": {"value": "{event.properties.opt_out}", "templating": "hog"}}
        validated = validate_inputs(inputs_schema, inputs)
        assert validated["opt_out"]["value"] == "{event.properties.opt_out}"
        assert "bytecode" in validated["opt_out"]

    @parameterized.expand(
        [
            ("valid_code", "let x := person.properties.email", False),
            ("hyphenated_code", "let x := person.properties.self-serve", True),
            ("subtraction_code", "let x := event.properties.count - total", False),
        ]
    )
    def test_hyphenated_property_detection_in_hog(self, _name, hog_code, should_error):
        if should_error:
            with self.assertRaises(ValidationError) as ctx:
                compile_hog(hog_code, "destination")
            error_msg = str(ctx.exception)
            assert "Hyphens are not supported" in error_msg
            assert "bracket notation" in error_msg
        else:
            compile_hog(hog_code, "destination")

    def test_non_failure_status_codes_schema_type_is_valid(self):
        inputs_schema = [
            {
                "key": "non_failure_status_codes",
                "type": "non_failure_status_codes",
                "label": "Ignored response codes",
                "required": False,
            }
        ]
        validated = validate_inputs_schema(inputs_schema)
        assert validated[0]["type"] == "non_failure_status_codes"
        assert validated[0]["key"] == "non_failure_status_codes"

    @parameterized.expand(
        [
            ("exact_numbers", [400, 429]),
            ("wildcards", ["4xx", "5xx"]),
            ("mixed", ["4xx", 500]),
            ("single_number", [400]),
            ("single_wildcard", ["4xx"]),
            ("empty_list", []),
        ]
    )
    def test_validate_non_failure_status_codes_accepts_valid_values(self, _name, value):
        inputs_schema = [{"key": "non_failure_status_codes", "type": "non_failure_status_codes", "required": False}]
        inputs = {"non_failure_status_codes": {"value": value}}
        validated = validate_inputs(inputs_schema, inputs)
        # Empty list short-circuits (falsy value path), but anything truthy round-trips intact
        if value:
            assert validated["non_failure_status_codes"]["value"] == value

    @parameterized.expand(
        [
            ("non_list_string", "4xx"),
            ("non_list_number", 400),
            ("non_list_dict", {"foo": "bar"}),
            ("invalid_wildcard_9xx", ["9xx"]),
            ("informational_wildcard_1xx", ["1xx"]),
            ("success_wildcard_2xx", ["2xx"]),
            ("redirect_wildcard_3xx", ["3xx"]),
            ("invalid_string", ["foo"]),
            ("out_of_range_low_negative", [-1]),
            ("out_of_range_low_below_400", [200]),
            ("out_of_range_low_399", [399]),
            ("out_of_range_high", [1000]),
            ("mixed_invalid", [400, "9xx"]),
            ("mixed_with_2xx", [500, "2xx"]),
            ("float_value", [400.5]),
            ("bool_value", [True]),
        ]
    )
    def test_validate_non_failure_status_codes_rejects_invalid_values(self, _name, value):
        inputs_schema = [{"key": "non_failure_status_codes", "type": "non_failure_status_codes", "required": False}]
        inputs = {"non_failure_status_codes": {"value": value}}
        with self.assertRaises(ValidationError):
            validate_inputs(inputs_schema, inputs)

    def test_posthog_ticket_tags_schema_type_is_valid(self):
        inputs_schema = [
            {
                "key": "tags",
                "type": "posthog_ticket_tags",
                "label": "Tags",
                "required": False,
            }
        ]
        validated = validate_inputs_schema(inputs_schema)
        assert validated[0]["type"] == "posthog_ticket_tags"
        assert validated[0]["key"] == "tags"

    def test_customer_analytics_account_properties_compiles_dict_values_to_bytecode(self):
        # Without the opt-in into transpilation, the dict values ship without bytecode and the
        # Node runtime sets the literal placeholder string instead of the interpolated value.
        clear_marker = {"__posthog_clear_property": True}
        inputs_schema = [{"key": "properties", "type": "customer_analytics_account_properties", "required": True}]
        inputs = {
            "properties": {
                "value": {
                    "Plan tier": "{event.properties.plan}",
                    "MRR": "5000",
                    "Property to clear": clear_marker,
                }
            }
        }

        validated = validate_inputs(inputs_schema, inputs)

        assert validated["properties"].get("bytecode") is not None
        assert validated["properties"]["value"]["Property to clear"] == clear_marker
        assert validated["properties"]["bytecode"]["Property to clear"] == clear_marker

    def test_customer_analytics_account_relationships_validates_assignment_dict(self):
        # Guards the type's registration in InputsSchemaItemSerializer's ChoiceField —
        # without it, publishing a workflow with the relationships node 400s.
        inputs_schema = [{"key": "relationships", "type": "customer_analytics_account_relationships", "required": True}]
        inputs = {"relationships": {"value": {"0197f9f0-1111-0000-0000-000000000000": {"type": "user", "id": 42}}}}

        validated = validate_inputs(inputs_schema, inputs)

        assert validated["relationships"].get("bytecode") is not None

    @parameterized.expand(
        [
            # Reproduces the original user report: a mixed literal prefix plus a workflow variable.
            ("template_workflow_variable", ["zendesk/{variables.zendesk_ticketid}"]),
            # Pure event-property substitution.
            ("template_event_property", ["{event.properties.region}"]),
            # Literal-only list still gets per-element bytecode — back-compat path.
            ("literal_only", ["top_20"]),
            # Mix of literal and templated tags in a single list.
            ("mixed_literal_and_templated", ["plan_enterprise", "{event.properties.region}"]),
        ]
    )
    def test_posthog_ticket_tags_compiles_per_element_bytecode(self, _name, value):
        # Regression guard for the InputsItemSerializer opt-in. Before posthog_ticket_tags
        # was added to the list of types that go through generate_template_bytecode, list
        # values shipped without a `bytecode` field, so the Node runtime had nothing to
        # interpolate against and tags ended up containing the literal placeholder text
        # (e.g. a tag literally named `zendesk/{variables.zendesk_ticketid}`).
        inputs_schema = [{"key": "tags", "type": "posthog_ticket_tags", "required": False}]
        inputs = {"tags": {"value": value}}
        validated = validate_inputs(inputs_schema, inputs, context_extra={"in_workflow": True})

        bytecode = validated["tags"].get("bytecode")
        assert bytecode is not None, "tags input must have bytecode after the opt-in"
        assert isinstance(bytecode, list), "list values compile to a list of per-element bytecode"
        assert len(bytecode) == len(value), "one bytecode entry per tag element"
        for entry in bytecode:
            assert isinstance(entry, list) and entry[:2] == ["_H", HOGQL_BYTECODE_VERSION], (
                "each element is itself a Hog bytecode array"
            )
        # The original value round-trips so the UI can still render the templated source string.
        assert validated["tags"]["value"] == value


class TestTaskInputTypeValidation(SimpleTestCase):
    # The task_* input types are authored programmatically (workflow API, MCP agents), so the
    # serializer is the only guard against a payload shape the tasks endpoint would reject at
    # run time - long after the workflow saved fine.
    @parameterized.expand(
        [
            ("repository_string", "task_repository", "example-org/example-repo", True),
            ("repository_list", "task_repository", ["example-org/example-repo", "example-org/example-docs"], True),
            ("repository_not_string", "task_repository", 123, False),
            ("repository_list_not_strings", "task_repository", [{"name": "example-org/example-repo"}], False),
            (
                "repository_list_too_long",
                "task_repository",
                [f"example-org/repo-{i}" for i in range(MAX_TASK_REPOSITORIES + 1)],
                False,
            ),
            ("model_full", "task_model", {"model": "claude-sonnet-5", "reasoning_effort": "high"}, True),
            ("model_without_effort", "task_model", {"model": "claude-sonnet-5"}, True),
            ("model_not_dict", "task_model", "claude-sonnet-5", False),
            ("model_value_not_string", "task_model", {"model": 5}, False),
            ("model_key_absent", "task_model", {"reasoning_effort": "high"}, False),
            ("model_value_empty_string", "task_model", {"model": ""}, False),
            ("installations_string_list", "task_mcp_installations", ["id-1", "id-2"], True),
            ("installations_not_list", "task_mcp_installations", "id-1", False),
            ("installations_not_strings", "task_mcp_installations", [1, 2], False),
            ("signals_scout_string", "signals_scout", "signals-scout-error-tracking", True),
            ("signals_scout_not_string", "signals_scout", 123, False),
            ("skills_string_list", "task_skills", ["error-triage", "db-runbook"], True),
            ("skills_not_list", "task_skills", "error-triage", False),
            ("skills_not_strings", "task_skills", [{"name": "error-triage"}], False),
            ("vision_scan_setup", "replay_vision_scan", {"type": "monitor", "prompt": "p"}, True),
            ("vision_scan_without_type", "replay_vision_scan", {"prompt": "p"}, False),
            ("vision_scan_not_object", "replay_vision_scan", "monitor", False),
        ]
    )
    def test_task_input_value_shapes(self, _name, schema_type, value, expect_valid):
        schema = [{"key": "field", "type": schema_type, "label": "Field", "required": False}]
        inputs = {"field": {"value": value}}

        if expect_valid:
            validate_inputs(schema, inputs)
        else:
            with pytest.raises(ValidationError):
                validate_inputs(schema, inputs)


class TestIntegrationFieldInputValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("numeric_id", 512345678, "512345678"),
            ("string_id", "512345678", "512345678"),
        ]
    )
    def test_integration_field_value_is_stored_as_a_string(self, _name, value, expected):
        schema = [{"key": "accountId", "type": "integration_field", "integration_key": "linkedinAdsIntegration"}]

        validated = validate_inputs(schema, {"accountId": {"value": value}})

        assert validated["accountId"]["value"] == expected


class TestChoiceInputTemplating(SimpleTestCase):
    CHOICE_SCHEMA = [
        {
            "key": "event_action",
            "type": "choice",
            "label": "Event action",
            "choices": [
                {"label": "Trigger", "value": "trigger"},
                {"label": "Resolve", "value": "resolve"},
            ],
            "required": True,
        }
    ]

    @parameterized.expand(
        [
            ("declared_choice", "trigger", False),
            ("templated_choice", "{event.event == 'x' ? 'resolve' : 'trigger'}", True),
        ]
    )
    def test_only_a_value_outside_the_declared_choices_is_compiled(self, _name, value, expect_bytecode):
        validated = validate_inputs(self.CHOICE_SCHEMA, {"event_action": {"value": value}})

        assert ("bytecode" in validated["event_action"]) is expect_bytecode


class TestReservedFunctionsUsed(SimpleTestCase):
    # The worker's async function registry is global, so the save-time check is the only thing
    # that stops user-authored hog from reaching a handler only PostHog's machinery should call.
    @parameterized.expand(
        [
            ("direct_call", "let res := sendEmail(inputs.email)", {"sendEmail"}),
            ("bare_reference", "let f := sendEmail", {"sendEmail"}),
            ("inside_block", "if (true) { sendEmail(inputs.email) }", {"sendEmail"}),
            ("inside_lambda", "let f := (to) -> sendEmail(to)", {"sendEmail"}),
            ("as_argument", "print(sendEmail)", {"sendEmail"}),
            ("two_names", "sendEmail(1)\nsendPushNotification(2)", {"sendEmail", "sendPushNotification"}),
            ("supported_function", "let res := fetch('https://example.com', {})", set()),
            ("similar_name", "let res := sendEmails(inputs.email)", set()),
            ("property_of_same_name", "return inputs.sendEmail", set()),
            ("string_only", "return f'sendEmail is not called here'", set()),
            ("does_not_parse", "let res := sendEmail(", set()),
        ]
    )
    def test_reserved_functions_used(self, _name: str, hog: str, expected: set[str]) -> None:
        assert reserved_functions_used(hog) == expected


class TestLiquidValidationOnSave(SimpleTestCase):
    schema: list[dict[str, Any]] = [
        {"key": "body", "type": "json", "required": True, "templating": "liquid"},
    ]
    inputs: dict[str, dict[str, Any]] = {"body": {"value": {"event": {"name": BROKEN_LIQUID}}}}

    def _save(self) -> dict:
        return validate_inputs(
            self.schema, deepcopy(self.inputs), context_extra={"get_team": lambda: SimpleNamespace(id=7)}
        )

    def _assert_rejected(self) -> None:
        with pytest.raises(ValidationError) as ctx:
            self._save()
        assert cast(dict, ctx.value.detail)["inputs"] == {"body": broken_liquid_error("event.name")}

    @parameterized.expand(
        [
            ("timeout", requests.Timeout("read timed out"), "request_failed", True),
            ("connection_refused", requests.ConnectionError("connection refused"), "request_failed", True),
            ("truncated_response", requests.exceptions.ChunkedEncodingError("truncated"), "request_failed", True),
            ("corrupt_encoding", requests.exceptions.ContentDecodingError("bad gzip"), "request_failed", True),
            ("server_without_its_key", cdp_response(503, {"error": "not configured"}), "server_error", True),
            ("server_error", cdp_response(500, {"error": "internal"}), "server_error", True),
            ("body_over_parse_budget", cdp_response(413, {"error": "Too large"}), "request_refused", False),
            ("key_mismatch", cdp_response(401, {"error": "Unauthorized"}), "request_refused", False),
            ("no_errors_field", cdp_response(200, {}), "unexpected_response", False),
            ("errors_not_a_dict", cdp_response(200, {"errors": ["body"]}), "unexpected_response", False),
            (
                "error_value_not_a_string",
                cdp_response(200, {"errors": {"body": {"message": "bad"}}}),
                "unexpected_response",
                False,
            ),
            ("deeply_nested_json", cdp_response(200, b"[" * 2000 + b"]" * 2000), "unexpected_response", False),
            ("not_json", cdp_response(200, b"<html>ok</html>"), "unexpected_response", False),
        ]
    )
    def test_a_failed_check_saves_and_pauses_only_while_the_server_is_unavailable(
        self, _name: str, failure: Exception | requests.Response, reason: str, pauses: bool
    ) -> None:
        before = REGISTRY.get_sample_value("cdp_liquid_validation_skipped_total", {"reason": reason}) or 0.0
        with fake_liquid_validate_api() as api, fake_monotonic_clock() as clock:
            api.fail_next(failure)
            with capture_logs() as logs:
                saved = self._save()
            assert saved["body"]["value"] == self.inputs["body"]["value"]
            assert [
                (entry.get("event"), entry.get("log_level"), entry.get("reason"), entry.get("team_id"))
                for entry in logs
                if entry.get("event") == "liquid_validation_skipped"
            ] == [("liquid_validation_skipped", "warning", reason, 7)]
            after = REGISTRY.get_sample_value("cdp_liquid_validation_skipped_total", {"reason": reason}) or 0.0
            assert after == before + 1.0

            clock.advance(30)
            if pauses:
                assert self._save()["body"]["value"] == self.inputs["body"]["value"]
                assert len(api.received) == 1
                clock.advance(31)
            self._assert_rejected()

        assert len(api.received) == 2

    def test_skips_call_without_pausing_when_remaining_budget_is_below_request_timeout(self) -> None:
        before = REGISTRY.get_sample_value("cdp_liquid_validation_skipped_total", {"reason": "budget_exceeded"}) or 0.0
        shared_context: dict[str, Any] = {"get_team": lambda: SimpleNamespace(id=7)}
        with fake_liquid_validate_api() as api, fake_monotonic_clock() as clock:
            assert (
                liquid_template_errors(
                    self.schema,
                    {"body": {"value": {"event": {"name": "{{ event.event }}"}}, "templating": "liquid"}},
                    shared_context,
                )
                == {}
            )
            clock.advance(3.5)
            with capture_logs() as logs:
                assert (
                    liquid_template_errors(
                        self.schema,
                        {"body": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}},
                        shared_context,
                    )
                    == {}
                )
            assert [entry.get("reason") for entry in logs if entry.get("event") == "liquid_validation_skipped"] == [
                "budget_exceeded"
            ]
            assert len(api.received) == 1
            self._assert_rejected()
        after = REGISTRY.get_sample_value("cdp_liquid_validation_skipped_total", {"reason": "budget_exceeded"}) or 0.0
        assert after == before + 1.0

    def test_duplicate_schema_key_uses_last_type_for_email_design_stripping(self) -> None:
        schema: list[dict[str, Any]] = [
            {"key": "payload", "type": "native_email"},
            {"key": "payload", "type": "json"},
        ]
        inputs: dict[str, dict[str, Any]] = {
            "payload": {"value": {"subject": "Hi", "design": {"raw": BROKEN_LIQUID}}, "templating": "liquid"}
        }
        with fake_liquid_validate_api() as api:
            errors = liquid_template_errors(schema, inputs, {"get_team": lambda: SimpleNamespace(id=7)})
        assert errors == {"payload": broken_liquid_error("design.raw")}
        assert api.received[0].values == {"payload": {"subject": "Hi", "design": {"raw": BROKEN_LIQUID}}}

    @parameterized.expand(
        [
            ("choice", "choice", BROKEN_LIQUID, broken_liquid_error("")),
            (
                "custom_dictionary",
                "posthog_ticket_tags",
                {"tag": BROKEN_LIQUID},
                broken_liquid_error("tag"),
            ),
        ]
    )
    def test_validates_all_non_secret_input_types_with_liquid_templating(
        self, _name: str, input_type: str, value: Any, expected_error: str
    ) -> None:
        schema: list[dict[str, Any]] = [
            {"key": "field", "type": input_type, "required": True, "choices": [{"label": "A", "value": "a"}]}
        ]
        inputs: dict[str, dict[str, Any]] = {"field": {"value": value, "templating": "liquid"}}
        with fake_liquid_validate_api():
            with pytest.raises(ValidationError) as ctx:
                validate_inputs(schema, inputs, context_extra={"get_team": lambda: SimpleNamespace(id=7)})
        assert cast(dict, ctx.value.detail)["inputs"] == {"field": expected_error}

    def test_validates_liquid_input_even_when_schema_disables_templating(self) -> None:
        schema: list[dict[str, Any]] = [{"key": "body", "type": "json", "required": True, "templating": False}]
        inputs: dict[str, dict[str, Any]] = {
            "body": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}
        }
        with fake_liquid_validate_api():
            with pytest.raises(ValidationError) as ctx:
                validate_inputs(schema, inputs, context_extra={"get_team": lambda: SimpleNamespace(id=7)})
        assert cast(dict, ctx.value.detail)["inputs"] == {"body": broken_liquid_error("event.name")}

    def test_makes_no_call_until_the_key_is_provisioned(self) -> None:
        with fake_liquid_validate_api(key_provisioned=False) as api:
            saved = self._save()

        assert saved["body"]["value"] == self.inputs["body"]["value"]
        assert api.received == []

    @parameterized.expand(
        [
            ("email_broken_subject", "email", f"Hello {BROKEN_LIQUID}", "clean", True),
            ("native_email_broken_subject", "native_email", f"Hello {BROKEN_LIQUID}", "clean", True),
            ("native_email_broken_design_only", "native_email", "Hello {{ person.name }}", BROKEN_LIQUID, False),
        ]
    )
    def test_validates_email_liquid_inputs_without_sending_editor_design(
        self, _name: str, email_type: str, subject: str, design_html: str, expect_error: bool
    ) -> None:
        schema: list[dict[str, Any]] = [{"key": "email", "type": email_type, "required": True}]
        inputs: dict[str, dict[str, Any]] = {
            "email": {
                "templating": "liquid",
                "value": {
                    "subject": subject,
                    "html": "<p>{{ person.name }}</p>",
                    "text": "Hi {{ person.name }}",
                    "to": {"email": "{{ person.properties.email }}", "name": ""},
                    "from": {"email": "sender@example.com", "name": "PostHog"},
                    "design": {"body": {"rows": [{"html": design_html}]}},
                },
            }
        }
        with fake_liquid_validate_api() as api:
            if expect_error:
                with pytest.raises(ValidationError) as ctx:
                    validate_inputs(schema, inputs, context_extra={"get_team": lambda: SimpleNamespace(id=7)})
                assert cast(dict, ctx.value.detail)["inputs"] == {"email": broken_liquid_error("subject", col=7)}
            else:
                saved = validate_inputs(schema, inputs, context_extra={"get_team": lambda: SimpleNamespace(id=7)})
                assert saved["email"]["value"]["subject"] == subject

        [sent] = api.received
        assert "design" not in sent.values["email"]
        assert sent.values["email"]["subject"] == subject

    def _start_http_stub(self, handler_cls: type[http.server.BaseHTTPRequestHandler]):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def test_streaming_response_exceeding_save_deadline_aborts_pending_read_without_pausing(self) -> None:
        from products.cdp.backend import validation

        release_handler = threading.Event()
        calls = 0

        class StallingThenValidatingHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                calls += 1
                if calls == 1:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    try:
                        self.wfile.write(b'{"errors":')
                        self.wfile.flush()
                        # Park until the client aborts at its tight deadline (well under the 5s read timeout).
                        release_handler.wait(timeout=5.0)
                    except OSError:
                        return
                    return
                payload = json.dumps({"errors": {"body": broken_liquid_error("event.name")}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return

        server, thread = self._start_http_stub(StallingThenValidatingHandler)
        previous_paused_until = validation._liquid_validation_paused_until
        validation._liquid_validation_paused_until = float("-inf")
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with (
                override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=[LIQUID_VALIDATE_KEY]),
                patch("posthog.plugins.plugin_server_api.CDP_API_URL", url),
                patch("products.cdp.backend.validation.LIQUID_VALIDATION_READ_TIMEOUT_SECONDS", 5.0),
                patch("products.cdp.backend.validation.LIQUID_VALIDATION_REQUEST_TIMEOUT_SECONDS", 0.05),
            ):
                started = monotonic()
                with capture_logs() as logs:
                    saved = validate_inputs(
                        self.schema,
                        self.inputs,
                        context_extra={
                            "get_team": lambda: SimpleNamespace(id=7),
                            "_liquid_validation_deadline": started + 0.5,
                        },
                    )
                release_handler.set()
                assert saved["body"]["value"] == self.inputs["body"]["value"]
                assert [entry.get("reason") for entry in logs if entry.get("event") == "liquid_validation_skipped"] == [
                    "budget_exceeded"
                ]

                # Per-save budget cutoff must not pause validation for the next save.
                with pytest.raises(ValidationError) as ctx:
                    self._save()
                assert cast(dict, ctx.value.detail)["inputs"] == {"body": broken_liquid_error("event.name")}
                assert calls == 2
        finally:
            release_handler.set()
            validation._liquid_validation_paused_until = previous_paused_until
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_streaming_response_exceeding_byte_limit_aborts_over_http_without_pausing(self) -> None:
        from products.cdp.backend import validation

        calls = 0

        class OversizedThenValidatingHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                calls += 1
                if calls == 1:
                    total = 1024 * 1024
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(total))
                    self.end_headers()
                    chunk = b"x" * 8192
                    try:
                        for _ in range(total // len(chunk)):
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except OSError:
                        return
                    return
                payload = json.dumps({"errors": {"body": broken_liquid_error("event.name")}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return

        server, thread = self._start_http_stub(OversizedThenValidatingHandler)
        previous_paused_until = validation._liquid_validation_paused_until
        validation._liquid_validation_paused_until = float("-inf")
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with (
                override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=[LIQUID_VALIDATE_KEY]),
                patch("posthog.plugins.plugin_server_api.CDP_API_URL", url),
            ):
                with capture_logs() as logs:
                    saved = self._save()
                assert saved["body"]["value"] == self.inputs["body"]["value"]
                assert [entry.get("reason") for entry in logs if entry.get("event") == "liquid_validation_skipped"] == [
                    "response_too_large"
                ]

                # Oversized response is a per-save outcome and must not pause subsequent saves.
                with pytest.raises(ValidationError) as ctx:
                    self._save()
                assert cast(dict, ctx.value.detail)["inputs"] == {"body": broken_liquid_error("event.name")}
                assert calls == 2
        finally:
            validation._liquid_validation_paused_until = previous_paused_until
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_non_200_status_returns_before_reading_stalled_or_oversized_body(self) -> None:
        from products.cdp.backend import validation

        release_handler = threading.Event()
        calls = 0

        class Non200BodyHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                calls += 1
                if calls == 1:
                    self.send_response(413)
                    self.send_header("Content-Length", "4096")
                    self.end_headers()
                    release_handler.wait(timeout=5.0)
                    return
                self.send_response(503)
                self.send_header("Content-Length", str(512 * 1024))
                self.end_headers()
                release_handler.wait(timeout=5.0)

            def log_message(self, format: str, *args: Any) -> None:
                return

        server, thread = self._start_http_stub(Non200BodyHandler)
        previous_paused_until = validation._liquid_validation_paused_until
        validation._liquid_validation_paused_until = float("-inf")
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with (
                override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=[LIQUID_VALIDATE_KEY]),
                patch("posthog.plugins.plugin_server_api.CDP_API_URL", url),
            ):
                with capture_logs() as logs_413:
                    self._save()
                assert [
                    entry.get("reason") for entry in logs_413 if entry.get("event") == "liquid_validation_skipped"
                ] == ["request_refused"]
                with capture_logs() as logs_503:
                    self._save()
                assert [
                    entry.get("reason") for entry in logs_503 if entry.get("event") == "liquid_validation_skipped"
                ] == ["server_error"]
                # 503 opened the 60s pause, so the third save skips without calling the server.
                self._save()
                assert calls == 2
        finally:
            release_handler.set()
            validation._liquid_validation_paused_until = previous_paused_until
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_truncated_200_response_pauses_validation_as_transport_failure(self) -> None:
        from products.cdp.backend import validation

        calls = 0

        class TruncatedHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                nonlocal calls
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                calls += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"errors":{}}')
                self.wfile.flush()

            def log_message(self, format: str, *args: Any) -> None:
                return

        server, thread = self._start_http_stub(TruncatedHandler)
        previous_paused_until = validation._liquid_validation_paused_until
        validation._liquid_validation_paused_until = float("-inf")
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with (
                override_settings(CDP_LIQUID_VALIDATE_JWT_SECRETS=[LIQUID_VALIDATE_KEY]),
                patch("posthog.plugins.plugin_server_api.CDP_API_URL", url),
            ):
                with capture_logs() as logs:
                    saved = self._save()
                assert saved["body"]["value"] == self.inputs["body"]["value"]
                assert [entry.get("reason") for entry in logs if entry.get("event") == "liquid_validation_skipped"] == [
                    "request_failed"
                ]
                self._save()
                assert calls == 1
        finally:
            validation._liquid_validation_paused_until = previous_paused_until
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)
