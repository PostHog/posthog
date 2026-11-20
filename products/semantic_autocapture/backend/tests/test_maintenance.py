import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from django.test import SimpleTestCase

from openai import OpenAI
from parameterized import parameterized

from products.semantic_autocapture.backend.facade.contracts import (
    ApprovedEvent,
    ApprovedExample,
    InteractionSignature,
    ProposedActionStep,
    SignatureInterpretation,
)
from products.semantic_autocapture.backend.logic.clustering import EMBEDDING_PREFIX, reading_text
from products.semantic_autocapture.backend.logic.maintenance import maintain_events

SEEN_AT = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
HOME = [1.0, 0.0, 0.0]


class _FakeGateway:
    """Confirms every interaction it is asked about, and records which ones."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def with_options(self, **_: Any) -> "_FakeGateway":
        return self

    def _create(self, **kwargs: Any) -> Any:
        content = kwargs["messages"][-1]["content"].split("New interactions:\n", 1)[1]
        lines = [line for line in content.splitlines() if line[:1].isdigit()]
        self.asked += lines
        decisions = [{"index": int(line.split(".", 1)[0]), "same_event": True, "reason": "same"} for line in lines]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"interactions": decisions})))]
        )


def _link(data_attr: str, label: str, href: str, event_type: str = "click") -> InteractionSignature:
    return InteractionSignature(
        path="/project/:id/insights",
        event_type=event_type,
        target_tag="a",
        label=label,
        data_attr=data_attr,
        ancestor="",
        href=href,
        clicks=10,
        people=3,
        first_seen=SEEN_AT,
        last_seen=SEEN_AT,
        sample_chain=f'a:attr__data-attr="{data_attr}"href="{href}"nth-child="1"nth-of-type="1"text="{label}"',
        sample_url="",
    )


def _reading(intent: str, event_name: str) -> SignatureInterpretation:
    return SignatureInterpretation(sentence=f"Click {intent}", intent=intent, event_name=event_name, nameable=True)


def _approved(name: str, example: InteractionSignature, reading: SignatureInterpretation) -> ApprovedEvent:
    step = ProposedActionStep(
        event_type=example.event_type,
        tag_name=None,
        selector=f'[data-attr="{example.data_attr}"]',
        text=None,
        href=None,
        href_matching=None,
        url=None,
        url_matching=None,
        members=[0],
    )
    return ApprovedEvent(
        name=name,
        description=reading.intent,
        steps=[step],
        examples=[ApprovedExample(signature=example, reading=reading)],
    )


def _embedder(vectors: dict[str, list[float]]) -> Any:
    return lambda text: vectors[text.removeprefix(EMBEDDING_PREFIX)]


OLD_HOME_LINK = _link("nav-apps-item", "Home", "/project/:id/home")
RAIL_HOME_LINK = _link("today-rail-home", "Home", "/project/:id/home")
HOME_READING = _reading("Open the home page", "home_opened")
RAIL_READING = _reading("Go to the home page", "home_opened")


class TestMaintainEvents(SimpleTestCase):
    def test_a_link_with_a_new_identifier_gets_a_step_on_the_approved_event(self) -> None:
        approved = [_approved("home_opened", OLD_HOME_LINK, HOME_READING)]
        replay = _link("seek-skip-forward", "Skip", "")
        vectors = {
            reading_text(HOME_READING): HOME,
            reading_text(RAIL_READING): HOME,
            reading_text(_reading("Skip ahead", "replay_skipped")): [0.0, 1.0, 0.0],
        }

        matches = maintain_events(
            cast(OpenAI, _FakeGateway()),
            1,
            approved,
            [RAIL_HOME_LINK, replay],
            [RAIL_READING, _reading("Skip ahead", "replay_skipped")],
            _embedder(vectors),
            ["data-attr"],
        )

        assert [(m.event, m.signature, m.step.selector if m.step else None) for m in matches] == [
            (0, 0, '[data-attr="today-rail-home"]')
        ]

    @parameterized.expand(
        [
            ("a_clearly_nearer_event_takes_the_signature", [0.8, 0.6, 0.0], [(0, True)]),
            ("two_events_about_as_near_send_it_to_review", [0.99, 0.14, 0.0], [(0, False), (1, False)]),
        ]
    )
    def test_a_signature_two_events_claim(
        self, _name: str, other_vector: list[float], expected: list[tuple[int, bool]]
    ) -> None:
        other_reading = _reading("Open the project overview", "project_overview_opened")
        approved = [
            _approved("home_opened", OLD_HOME_LINK, HOME_READING),
            _approved("project_overview_opened", _link("overview", "Home", "/project/:id/home"), other_reading),
        ]
        vectors = {reading_text(HOME_READING): HOME, reading_text(other_reading): other_vector}
        vectors[reading_text(RAIL_READING)] = HOME

        matches = maintain_events(
            cast(OpenAI, _FakeGateway()),
            1,
            approved,
            [RAIL_HOME_LINK],
            [RAIL_READING],
            _embedder(vectors),
            ["data-attr"],
        )

        assert [(m.event, m.step is not None) for m in matches] == expected

    @parameterized.expand(
        [
            ("a_change_is_never_offered_to_a_click_event", _link("today-rail-home", "Home", "/x", event_type="change")),
            ("a_link_sharing_no_target_or_label_is_not_offered", _link("rail-hub", "View all", "/project/:id/all")),
            ("a_signature_an_approved_step_already_counts_is_not_offered", _link("nav-apps-item", "Home", "/x")),
        ]
    )
    def test_signatures_that_are_never_offered(self, _name: str, candidate: InteractionSignature) -> None:
        approved = [_approved("home_opened", OLD_HOME_LINK, HOME_READING)]
        gateway = _FakeGateway()

        matches = maintain_events(
            cast(OpenAI, gateway),
            1,
            approved,
            [candidate],
            [RAIL_READING],
            _embedder({reading_text(HOME_READING): HOME, reading_text(RAIL_READING): HOME}),
            ["data-attr"],
        )

        assert matches == []
        assert gateway.asked == []
