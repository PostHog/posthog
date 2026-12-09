from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized
from rest_framework.exceptions import ValidationError

from products.workflows.backend.services.transactional_steps import (
    EmailSendClass,
    email_send_class,
    require_transactional_steps_allowed,
    with_canonical_category_ids,
)
from products.workflows.backend.templates import load_global_templates


def _trigger(trigger_type: str, *event_ids: str) -> dict[str, Any]:
    config: dict[str, Any] = {"type": trigger_type}
    if event_ids:
        config["filters"] = {"events": [{"id": event_id, "type": "events"} for event_id in event_ids]}
    return {"id": "trigger", "type": "trigger", "config": config}


def _email(step_id: str = "email", category_type: str | None = "transactional", **step: Any) -> dict[str, Any]:
    config = {"template_id": "template-email"}
    if category_type is not None:
        config["message_category_type"] = category_type
    return {"id": step_id, "name": step_id, "type": "function_email", "config": config, **step}


SUPPORT = _trigger("internal-event", "$conversation_message_sent")
ON_EVENT = _trigger("event", "$pageview")


class TestEmailSendClass(SimpleTestCase):
    @parameterized.expand(
        [
            ("api_send", "transactional_emails", _trigger("api"), _email("transactional_email"), EmailSendClass.API),
            ("code_send", "transactional_email_keys", _trigger("api"), _email("transactional_email"), "api"),
            ("another_step_of_an_api_send", "transactional_emails", _trigger("api"), _email("receipt_2"), "marketing"),
            (
                "reserved_step_sent_as_marketing",
                "transactional_emails",
                _trigger("api"),
                _email("transactional_email", "marketing"),
                "marketing",
            ),
            ("reserved_id_without_origin", None, _trigger("api"), _email("transactional_email"), "legacy"),
            (
                "reserved_id_off_the_api_trigger",
                "transactional_emails",
                ON_EVENT,
                _email("transactional_email"),
                "legacy",
            ),
            ("support_internal_event", None, SUPPORT, _email(), "support"),
            (
                "support_name_on_an_analytics_event",
                None,
                _trigger("event", "$conversation_message_sent"),
                _email(),
                "legacy",
            ),
            (
                "support_beside_another_event",
                None,
                _trigger("internal-event", "$conversation_message_sent", "$x"),
                _email(),
                "legacy",
            ),
            ("marketing_on_support", None, SUPPORT, _email(category_type="marketing"), "marketing"),
            ("no_category_type", None, ON_EVENT, _email(category_type=None), "marketing"),
            ("event_workflow", None, ON_EVENT, _email(), "legacy"),
            ("batch_workflow", None, _trigger("batch"), _email(), "marketing"),
            ("schedule_workflow", None, _trigger("schedule"), _email(), "marketing"),
            ("broadcast", "broadcasts", ON_EVENT, _email(), "marketing"),
            ("broadcast_on_a_support_trigger", "broadcasts", SUPPORT, _email(), "marketing"),
            ("generic_email_step", None, ON_EVENT, {**_email(), "type": "function"}, "legacy"),
            ("sandbox_email_step", None, ON_EVENT, {**_email(), "type": "email_sandbox"}, "legacy"),
            (
                "generic_webhook_step",
                None,
                ON_EVENT,
                {
                    **_email(),
                    "type": "function",
                    "config": {"template_id": "template-webhook", "message_category_type": "transactional"},
                },
                "marketing",
            ),
        ]
    )
    def test_class(
        self, _name: str, origin_product: str | None, trigger: dict, step: dict, expected: EmailSendClass
    ) -> None:
        assert email_send_class(origin_product=origin_product, actions=[trigger, step], step=step) == expected


class TestRequireTransactionalStepsAllowed(SimpleTestCase):
    @parameterized.expand(
        [
            ("new_event_workflow", None, [ON_EVENT, _email()], [], False),
            ("new_support_workflow", None, [SUPPORT, _email()], [], True),
            ("new_marketing_workflow", None, [ON_EVENT, _email(category_type="marketing")], [], True),
            ("api_send_workflow", "transactional_emails", [_trigger("api"), _email("transactional_email")], [], True),
            (
                "stored_extra_step_in_an_api_send_workflow",
                "transactional_emails",
                [_trigger("api"), _email("transactional_email"), _email("receipt_2")],
                [[_trigger("api"), _email("transactional_email"), _email("receipt_2")]],
                False,
            ),
            (
                "stored_steps_of_an_event_workflow_with_a_send_api_origin",
                "transactional_emails",
                [ON_EVENT, _email("receipt_1"), _email("receipt_2")],
                [[ON_EVENT, _email("receipt_1"), _email("receipt_2")]],
                True,
            ),
            (
                "new_step_in_an_event_workflow_with_a_send_api_origin",
                "transactional_emails",
                [ON_EVENT, _email("receipt_1"), _email("receipt_2")],
                [[ON_EVENT, _email("receipt_1")]],
                False,
            ),
            ("reserved_id_as_marketing", None, [ON_EVENT, _email("transactional_email", "marketing")], [], False),
            ("reserved_push_id", None, [ON_EVENT, {"id": "transactional_push", "type": "function_push"}], [], False),
            ("stored_live_step", None, [ON_EVENT, _email()], [[ON_EVENT, _email()], None], True),
            ("stored_draft_step", None, [ON_EVENT, _email()], [[ON_EVENT], [ON_EVENT, _email()]], True),
            ("another_step_id", None, [ON_EVENT, _email("other")], [[ON_EVENT, _email()], None], False),
            ("stored_as_marketing", None, [ON_EVENT, _email()], [[ON_EVENT, _email(category_type="marketing")]], False),
            ("stored_under_support", None, [ON_EVENT, _email()], [[SUPPORT, _email()]], False),
            ("stored_under_batch", None, [ON_EVENT, _email()], [[_trigger("batch"), _email()]], False),
            ("switched_to_batch", None, [_trigger("batch"), _email()], [[ON_EVENT, _email()]], False),
            ("switched_to_schedule", None, [_trigger("schedule"), _email()], [[ON_EVENT, _email()]], False),
            ("stored_broadcast", "broadcasts", [_trigger("batch"), _email()], [[_trigger("batch"), _email()]], False),
            (
                "unhashable_step_id",
                None,
                [ON_EVENT, {**_email(), "id": ["x"]}],
                [[ON_EVENT, {**_email(), "id": ["x"]}]],
                False,
            ),
        ]
    )
    def test_write(self, _name: str, origin_product: str | None, actions: list, stored: list, allowed: bool) -> None:
        try:
            require_transactional_steps_allowed(origin_product=origin_product, actions=actions, stored=stored)
        except ValidationError:
            assert not allowed
        else:
            assert allowed

    def test_every_global_template_saves(self) -> None:
        refused = []
        for template in load_global_templates():
            try:
                require_transactional_steps_allowed(origin_product=None, actions=template["actions"], stored=[])
            except ValidationError:
                refused.append(template["id"])

        assert refused == []


class TestWithCanonicalCategoryIds(SimpleTestCase):
    @parameterized.expand(
        [
            ("email_step", "function_email", "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"),
            ("push_step", "function_push", "0190a1b2c3d47e5f8a9b0c1d2e3f4a5b"),
        ]
    )
    def test_respells_only_email_steps(self, _name: str, step_type: str, compared_id: str) -> None:
        step = {"id": "step", "type": step_type, "config": {"message_category_id": "0190a1b2c3d47e5f8a9b0c1d2e3f4a5b"}}

        [compared] = with_canonical_category_ids([step])

        assert compared["config"]["message_category_id"] == compared_id
