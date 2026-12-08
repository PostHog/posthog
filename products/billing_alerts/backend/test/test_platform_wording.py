from datetime import UTC, datetime
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.alerts_platform.backend.facade.contracts import AlertEventKind, AnnouncedTransition, MessageDetail
from products.billing_alerts.backend.platform_wording import describe_transition

AT = datetime(2026, 6, 23, 12, 0, tzinfo=UTC)


def _transition(*, metric: str, value: float | None, condition: dict[str, Any]) -> AnnouncedTransition:
    return AnnouncedTransition(
        grouping_key="",
        kind=AlertEventKind.FIRING,
        episode_started_at=AT,
        value=value,
        labels={},
        condition=condition,
        source_config={"metric": metric, "condition": condition},
        error_message=None,
        occurred_at=AT,
        configuration_id="00000000-0000-0000-0000-000000000001",
    )


class TestBillingAlertWording(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "spend_in_dollars_and_cents",
                "spend",
                1234.5,
                {"threshold_value": "1000"},
                (("Current period spend", "$1,234.50"), ("Threshold", "$1,000.00")),
            ),
            (
                "projected_spend_rounds_half_a_cent_up",
                "projected_spend",
                99.995,
                {"threshold_value": "100.505000"},
                (("Projected period spend", "$100.00"), ("Threshold", "$100.51")),
            ),
            (
                "no_amount_states_the_threshold_alone",
                "spend",
                None,
                {"threshold_value": "50"},
                (("Threshold", "$50.00"),),
            ),
            (
                "an_unreadable_threshold_is_left_out",
                "spend",
                10.0,
                {"threshold_value": "lots"},
                (("Current period spend", "$10.00"),),
            ),
        ]
    )
    def test_a_message_states_amounts_in_usd_with_cents(
        self,
        _name: str,
        metric: str,
        value: float | None,
        condition: dict[str, Any],
        expected: tuple[tuple[str, str], ...],
    ) -> None:
        description = describe_transition(
            project_id=1, transition=_transition(metric=metric, value=value, condition=condition)
        )

        assert description.details == tuple(MessageDetail(label=label, value=text) for label, text in expected)
