import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from django.test import SimpleTestCase

from openai import OpenAI
from parameterized import parameterized

from products.semantic_autocapture.backend.facade.contracts import (
    InteractionSignature,
    SignatureCluster,
    SignatureInterpretation,
)
from products.semantic_autocapture.backend.logic import labeling

CLICKED_AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


class _FakeGateway:
    """Accepts every member whose description mentions a replay and rejects the rest, and merges every event
    except the ones named in kept_apart."""

    def __init__(
        self, drop_verdict_for: int | None = None, same_names: bool = False, kept_apart: frozenset[str] = frozenset()
    ) -> None:
        self.calls = 0
        self.drop_verdict_for = drop_verdict_for
        self.same_names = same_names
        self.kept_apart = kept_apart
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def with_options(self, **_: Any) -> "_FakeGateway":
        return self

    def _create(self, **kwargs: Any) -> Any:
        self.calls += 1
        lines = [line for line in kwargs["messages"][-1]["content"].splitlines() if line[:1].isdigit()]
        if kwargs["messages"][0]["content"] == labeling.NAME_CHECK_PROMPT:
            decisions = [
                {
                    "index": shown,
                    "same_as_first": shown == 0 or self.same_names,
                    "name": "" if shown == 0 or self.same_names else f"Other {shown}",
                }
                for shown in range(len(lines))
            ]
            content = json.dumps({"groups": decisions})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        if kwargs["messages"][0]["content"] == labeling.MERGE_CHECK_PROMPT:
            names = [line.split(". ", 1)[1].split(":", 1)[0] for line in lines]
            decisions = [
                {"index": shown, "reason": "same page", "same_as_first": name not in self.kept_apart}
                for shown, name in enumerate(names)
            ]
            content = json.dumps({"groups": decisions})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        verdicts = []
        for line in lines:
            position = int(line.split(".", 1)[0])
            if position == self.drop_verdict_for:
                continue
            belongs = "replay" in line
            verdicts.append(
                {"index": position, "belongs": belongs, "reason": "replay control" if belongs else "not replay"}
            )
        content = json.dumps(
            {
                "name": "Replay Seeked!",
                "description": "Move through a session recording.",
                "justification": "All are the player's seekbar.",
                "confidence": 1.4,
                "members": verdicts,
            }
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def _signature(
    clicks: int,
    event_type: str = "click",
    target_tag: str = "div",
    data_attr: str = "",
    label_is_value: bool = False,
    href: str = "",
) -> InteractionSignature:
    return InteractionSignature(
        path="/",
        event_type=event_type,
        target_tag=target_tag,
        label="",
        data_attr=data_attr,
        ancestor="",
        href=href,
        clicks=clicks,
        people=1,
        first_seen=CLICKED_AT,
        last_seen=CLICKED_AT,
        sample_chain="",
        sample_url="",
        label_is_value=label_is_value,
    )


def _interpretation(sentence: str, event_name: str) -> SignatureInterpretation:
    return SignatureInterpretation(sentence=sentence, intent=f"Do {event_name}", event_name=event_name, nameable=True)


SIGNATURES = [
    _signature(300),
    _signature(200),
    _signature(100),
    _signature(50),
    _signature(40),
    _signature(30),
    _signature(20, target_tag="input"),
    _signature(10, event_type="change", target_tag="input"),
    _signature(9, target_tag="button", data_attr="replay-speed", label_is_value=True),
    _signature(8, target_tag="button", data_attr="replay-speed-2x"),
    _signature(500, target_tag="a", href="/dashboard"),
    _signature(300, target_tag="a", href="/dashboard"),
    _signature(200, target_tag="a", href="/persons"),
    _signature(100, target_tag="a", href="/dashboard"),
    _signature(150, target_tag="a", href="/persons"),
    _signature(50, target_tag="button", href="/dashboard"),
]
INTERPRETATIONS = [
    _interpretation("Click div styled as replay seekbar", "replay_seeked"),
    _interpretation("Click div styled as replay slider", "replay_seekbar_slid"),
    _interpretation("Click button labeled Save", "flag_saved"),
    _interpretation("Click button labeled Reload", "events_reloaded"),
    _interpretation("Click button identified as replay-speed", "replay_speed_changed"),
    _interpretation("Click menu item styled as replay speed option", "replay_speed_picked"),
    _interpretation("Click input labeled replay search", "replay_search_entered"),
    _interpretation("Change input labeled replay search", "replay_search_entered"),
    _interpretation('Click button with a changing label such as "1x" identified as replay-speed', "replay_speed_set"),
    _interpretation('Click button labeled "2x" identified as replay-speed-2x', "replay_speed_set"),
    _interpretation('Click link labeled "Dashboards" linking to /dashboard', "dashboards_opened"),
    _interpretation('Click link labeled "Back" linking to /dashboard', "back_navigated"),
    _interpretation('Click link labeled "Persons" linking to /persons', "persons_opened"),
    _interpretation('Click link labeled "Dashboard templates" linking to /dashboard', "dashboard_templates_opened"),
    _interpretation('Click link labeled "Back" linking to /persons', "back_navigated"),
    _interpretation('Click button labeled "Dismiss" linking to /dashboard', "notice_dismissed"),
]


class TestLabelClusters(SimpleTestCase):
    def test_rejected_members_leave_the_event_and_singletons_cost_no_call(self) -> None:
        gateway = _FakeGateway()
        clusters = [
            SignatureCluster(members=[0, 1, 2], representative=0, clicks=600, event_names=["replay_seeked"]),
            SignatureCluster(members=[3], representative=3, clicks=50, event_names=["events_reloaded"]),
        ]

        merged, single = labeling.label_clusters(
            team_id=1,
            clusters=clusters,
            signatures=SIGNATURES,
            interpretations=INTERPRETATIONS,
            client=cast(OpenAI, gateway),
        )

        assert gateway.calls == 1
        assert (merged.name, merged.members, merged.confidence) == ("replay_seeked", [0, 1], 1.0)
        assert [(verdict.index, verdict.reason) for verdict in merged.rejected] == [(2, "not replay")]
        assert (single.name, single.description, single.members, single.rejected) == (
            "events_reloaded",
            "Do events_reloaded",
            [3],
            [],
        )

    @parameterized.expand(
        [
            ("renamed_apart", False, [("other_1", [4, 5]), ("replay_seeked", [0, 1]), ("events_reloaded", [3])]),
            ("merged_into_one_event", True, [("replay_seeked", [0, 1, 4, 5]), ("events_reloaded", [3])]),
        ]
    )
    def test_clusters_named_alike_are_checked_against_the_most_used_one(
        self, _: str, same_names: bool, expected: list[tuple[str, list[int]]]
    ) -> None:
        gateway = _FakeGateway(same_names=same_names)
        # The less used cluster comes first, so the shared name must follow clicks, not list order.
        clusters = [
            SignatureCluster(members=[4, 5], representative=4, clicks=70, event_names=["replay_speed_changed"]),
            SignatureCluster(members=[0, 1], representative=0, clicks=500, event_names=["replay_seeked"]),
            SignatureCluster(members=[3], representative=3, clicks=50, event_names=["events_reloaded"]),
        ]

        labels = labeling.label_clusters(
            team_id=1,
            clusters=clusters,
            signatures=SIGNATURES,
            interpretations=INTERPRETATIONS,
            client=cast(OpenAI, gateway),
        )

        assert gateway.calls == 3
        assert [(label.name, label.members) for label in labels] == expected

    def test_a_confirmed_duplicate_merges_into_the_more_used_event_without_chaining(self) -> None:
        # The two back links become one event that shares a link target with dashboards opened and another with
        # persons opened. Persons opened and dashboards opened share none, so no call compares them. The Dismiss
        # button only sits inside a link to the dashboards.
        gateway = _FakeGateway(same_names=True, kept_apart=frozenset({"dashboard_templates_opened"}))
        clusters = [
            SignatureCluster(members=[index], representative=index, clicks=0, event_names=[])
            for index in (10, 11, 12, 13, 14, 15)
        ]

        labels = labeling.label_clusters(
            team_id=1,
            clusters=clusters,
            signatures=SIGNATURES,
            interpretations=INTERPRETATIONS,
            client=cast(OpenAI, gateway),
        )

        assert [(label.name, label.members) for label in labels] == [
            ("dashboards_opened", [10, 11, 14]),
            ("persons_opened", [12]),
            ("dashboard_templates_opened", [13]),
            ("notice_dismissed", [15]),
        ]

    def test_a_click_and_a_change_on_one_field_become_two_events(self) -> None:
        gateway = _FakeGateway()
        cluster = SignatureCluster(members=[6, 7], representative=6, clicks=30, event_names=["replay_search_entered"])

        labels = labeling.label_clusters(
            team_id=1,
            clusters=[cluster],
            signatures=SIGNATURES,
            interpretations=INTERPRETATIONS,
            client=cast(OpenAI, gateway),
        )

        assert sorted((label.name, label.members) for label in labels) == [
            ("replay_changed", [7]),
            ("replay_seeked", [6]),
        ]

    def test_a_control_whose_label_is_a_value_gets_an_event_of_its_own(self) -> None:
        cluster = SignatureCluster(members=[8, 9], representative=8, clicks=17, event_names=["replay_speed_set"])

        labels = labeling.label_clusters(
            team_id=1,
            clusters=[cluster],
            signatures=SIGNATURES,
            interpretations=INTERPRETATIONS,
            client=cast(OpenAI, _FakeGateway()),
        )

        assert sorted((label.name, label.members) for label in labels) == [
            ("replay_seeked", [9]),
            ("replay_speed_clicked", [8]),
        ]

    def test_a_member_without_a_verdict_is_an_error(self) -> None:
        cluster = SignatureCluster(members=[0, 1], representative=0, clicks=500, event_names=["replay_seeked"])

        with self.assertRaisesMessage(ValueError, "members [1]"):
            labeling.label_clusters(
                team_id=1,
                clusters=[cluster],
                signatures=SIGNATURES,
                interpretations=INTERPRETATIONS,
                client=cast(OpenAI, _FakeGateway(drop_verdict_for=1)),
            )
