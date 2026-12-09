import re
from datetime import UTC, datetime
from typing import Any

from django.test import SimpleTestCase

from parameterized import parameterized

from products.semantic_autocapture.backend.facade.contracts import (
    ClusterLabel,
    InteractionSignature,
    ProposedActionStep,
)
from products.semantic_autocapture.backend.logic.actions import (
    SignatureIndex,
    href_pattern,
    propose_action,
    step_matches,
    url_pattern,
)

SEEN_AT = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
DATA_ATTRIBUTES = ["data-attr", "data-test"]


def _chain(control: str, container: str = "") -> str:
    above = f'div:{container}nth-child="1"nth-of-type="1";' if container else ""
    return f'{control}nth-child="1"nth-of-type="1";{above}body:nth-child="2"nth-of-type="1"'


def _signature(**overrides: Any) -> InteractionSignature:
    fields: dict[str, Any] = {
        "path": "/project/:id/dashboard/:id",
        "event_type": "click",
        "target_tag": "button",
        "label": "",
        "data_attr": "",
        "ancestor": "",
        "href": "",
        "clicks": 10,
        "people": 3,
        "first_seen": SEEN_AT,
        "last_seen": SEEN_AT,
        "sample_chain": "",
        "sample_url": "",
    }
    return InteractionSignature(**{**fields, **overrides})


def _identified(data_attr: str, target_tag: str = "button", **overrides: Any) -> InteractionSignature:
    control = _chain(f'{target_tag}:attr__data-attr="{data_attr}"')
    return _signature(**{"data_attr": data_attr, "target_tag": target_tag, "sample_chain": control, **overrides})


DASHBOARD = "/project/:id/dashboard/:id"
DASHBOARD_URL = url_pattern(DASHBOARD)


class TestProposeAction(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "identifier_only_the_event_uses_needs_no_page",
                [
                    _identified("invite-member", path="/project/:id/settings/members"),
                    _identified("invite-member", path="/project/:id/settings/project"),
                    _identified("save"),
                ],
                [0, 1],
                [(None, '[data-attr="invite-member"]', None, None, None, [0, 1])],
                [],
            ),
            (
                "identifier_shared_with_another_page_is_kept_to_the_event_page",
                [_identified("more-button"), _identified("more-button", path="/project/:id/feature_flags")],
                [0],
                [(None, '[data-attr="more-button"]', None, None, DASHBOARD_URL, [0])],
                [],
            ),
            (
                "links_under_one_identifier_are_told_apart_by_href",
                [
                    _identified("nav-item", target_tag="a", label="Dashboards", href="/project/:id/dashboard"),
                    _identified("nav-item", target_tag="a", label="Insights", href="/project/:id/insights"),
                ],
                [0],
                [(None, '[data-attr="nav-item"]', None, href_pattern("/project/:id/dashboard"), None, [0])],
                [],
            ),
            (
                "a_label_that_is_a_value_is_never_matched",
                [
                    _identified("date-filter", label="Last 7 days", label_is_value=True),
                    _signature(label="Acme dashboard", label_is_value=True, sample_chain=_chain("button:")),
                ],
                [0, 1],
                [(None, '[data-attr="date-filter"]', None, None, None, [0])],
                [1],
            ),
            (
                "a_control_named_only_by_its_container_is_kept_to_its_page",
                [
                    _signature(
                        target_tag="div",
                        ancestor="rrweb-controller",
                        sample_chain=_chain("div.seekbar:", 'attr__data-attr="rrweb-controller"'),
                    ),
                    _signature(target_tag="div", sample_chain=_chain("div.row:")),
                ],
                [0, 1],
                [("div", '[data-attr="rrweb-controller"]', None, None, DASHBOARD_URL, [0])],
                [1],
            ),
            (
                "pages_of_one_container_step_become_one_step",
                [
                    _signature(
                        target_tag="div",
                        ancestor="rrweb-controller",
                        sample_chain=_chain("div.seekbar:", 'attr__data-attr="rrweb-controller"'),
                    ),
                    _signature(
                        path="/project/:id/replay/home",
                        target_tag="div",
                        ancestor="rrweb-controller",
                        sample_chain=_chain("div.seekbar:", 'attr__data-attr="rrweb-controller"'),
                    ),
                    _signature(
                        path="/project/:id/experiments/:id",
                        target_tag="div",
                        ancestor="rrweb-controller",
                        sample_chain=_chain("div.seekbar:", 'attr__data-attr="rrweb-controller"'),
                    ),
                ],
                [0, 1],
                [
                    (
                        "div",
                        '[data-attr="rrweb-controller"]',
                        None,
                        None,
                        url_pattern("/project/:id/dashboard/:id", "/project/:id/replay/home"),
                        [0, 1],
                    )
                ],
                [],
            ),
            (
                "a_label_in_an_unnamed_dialog_is_kept_to_its_page",
                [_signature(label="Cancel", ancestor="a dialog", sample_chain=_chain('button:text="Cancel"'))],
                [0],
                [(None, None, "Cancel", None, DASHBOARD_URL, [0])],
                [],
            ),
            (
                "a_label_inside_an_identified_container_needs_no_page",
                [
                    _signature(
                        label="Close",
                        data_attr="persons-modal",
                        sample_chain=_chain('button:attr__aria-label="Close"', 'attr__data-attr="persons-modal"'),
                    )
                ],
                [0],
                [(None, '[data-attr="persons-modal"] [aria-label="Close"]', None, None, None, [0])],
                [],
            ),
            (
                "a_form_without_a_name_is_submitted_on_its_page",
                [
                    _signature(
                        event_type="submit",
                        target_tag="form",
                        sample_chain=_chain('form:attr__id="feature-flag"'),
                    ),
                    _signature(
                        path="/project/:id/surveys/:id",
                        event_type="submit",
                        target_tag="form",
                        sample_chain=_chain('form:attr__id="survey"'),
                    ),
                ],
                [0],
                [("form", None, None, None, DASHBOARD_URL, [0])],
                [],
            ),
            (
                "a_text_on_a_div_is_not_matched_when_a_link_inside_a_div_shows_it",
                [
                    _signature(target_tag="div", label="Home", sample_chain=_chain('div.tab:text="Home"')),
                    _identified(
                        "rail-home",
                        target_tag="a",
                        label="Home",
                        sample_chain=_chain('a:attr__data-attr="rail-home"text="Home"', 'attr__class="rail"'),
                    ),
                ],
                [0],
                [],
                [0],
            ),
            (
                "an_identifier_on_a_container_keeps_the_clicked_tag_and_its_page",
                [
                    _signature(
                        target_tag="textarea",
                        data_attr="side-panel",
                        sample_chain=_chain("textarea.composer:", 'attr__data-attr="side-panel"'),
                    )
                ],
                [0],
                [("textarea", '[data-attr="side-panel"]', None, None, DASHBOARD_URL, [0])],
                [],
            ),
            (
                "a_click_and_a_change_on_one_field_stay_apart",
                [
                    _identified("search", target_tag="input"),
                    _identified("search", target_tag="input", event_type="change"),
                ],
                [0],
                [(None, '[data-attr="search"]', None, None, None, [0])],
                [],
            ),
        ]
    )
    def test_propose_action(
        self,
        _name: str,
        signatures: list[InteractionSignature],
        members: list[int],
        expected_steps: list[tuple[str | None, str | None, str | None, str | None, str | None, list[int]]],
        expected_for_review: list[int],
    ) -> None:
        label = ClusterLabel(
            name="event", description="", justification="", confidence=1.0, members=members, rejected=[]
        )

        action = propose_action(label, signatures, DATA_ATTRIBUTES)

        assert [(s.tag_name, s.selector, s.text, s.href, s.url, s.members) for s in action.steps] == expected_steps
        assert all(s.event_type == signatures[s.members[0]].event_type for s in action.steps)
        assert action.for_review == expected_for_review

    @parameterized.expand(
        [
            ("identifier_in_a_cut_chain", {"selector": '[data-attr="save"]'}),
            ("role_named_only_by_the_ancestor_phrase", {"tag_name": "button", "selector": '[role="dialog"]'}),
            ("text_with_quotes_in_the_chain", {"text": 'Say "hi"'}),
            ("text_on_an_attribute_whose_name_ends_in_text", {"text": "Home"}),
            ("selector_value_with_a_quote", {"selector": '[aria-label="Say \\"hi\\""]'}),
            ("link_target_only", {"href": href_pattern("/project/:id/insights")}),
            ("submitted_form", {"event_type": "submit", "tag_name": "form"}),
        ]
    )
    def test_index_finds_every_signature_a_step_matches(self, _name: str, fields: dict[str, Any]) -> None:
        signatures = [
            _signature(data_attr="save", sample_chain=_chain("button:")),
            _signature(ancestor="a dialog", sample_chain=_chain("button.close:")),
            _signature(label="Hello", sample_chain=_chain('span:text="Say \\"hi\\""')),
            _signature(label='Say "hi"', sample_chain=_chain('button:attr__aria-label="Say \\"hi\\""')),
            _signature(sample_chain=_chain('img:attr__alt-text="Home"')),
            _signature(
                target_tag="a", href="/project/2/insights", sample_chain=_chain('a:attr__href="/project/2/insights"')
            ),
            _signature(event_type="submit", target_tag="form", sample_chain=_chain("form:")),
            _signature(
                event_type="submit", target_tag="form", path="/project/:id/surveys", sample_chain=_chain("form:")
            ),
        ]
        step = ProposedActionStep(
            **{
                "event_type": "click",
                "tag_name": None,
                "selector": None,
                "text": None,
                "href": None,
                "href_matching": None,
                "url": None,
                "url_matching": None,
                "members": [],
                **fields,
            }
        )

        expected = [index for index, signature in enumerate(signatures) if step_matches(step, signature)]

        assert expected
        assert SignatureIndex(signatures).matching(step) == expected

    @parameterized.expand(
        [
            ("id_segments_match_any_id", [DASHBOARD], "https://us.posthog.com/project/2/dashboard/77?x=1#tile", True),
            ("a_deeper_page_does_not_match", [DASHBOARD], "https://us.posthog.com/project/2/dashboard/77/edit", False),
            ("another_section_does_not_match", [DASHBOARD], "https://us.posthog.com/project/2/dashboards", False),
            (
                "a_short_id_without_a_digit_matches_any_id",
                ["/project/:id/replay/playlists/PWCjZxer"],
                "https://us.posthog.com/project/2/replay/playlists/aB3dE5fG",
                True,
            ),
            (
                "a_camel_case_tab_name_is_not_an_id",
                ["/project/:id/groups/:id/:id/sessionRecordings"],
                "https://us.posthog.com/project/2/groups/0/acme/events",
                False,
            ),
            (
                "any_of_several_pages_matches",
                [DASHBOARD, "/project/:id/feature_flags"],
                "https://us.posthog.com/project/2/feature_flags",
                True,
            ),
            (
                "a_page_outside_several_pages_does_not_match",
                [DASHBOARD, "/project/:id/feature_flags"],
                "https://us.posthog.com/project/2/feature_flags/12",
                False,
            ),
        ]
    )
    def test_url_pattern(self, _name: str, paths: list[str], url: str, matches: bool) -> None:
        pattern = url_pattern(*paths)
        assert pattern is not None
        assert bool(re.search(pattern, url)) is matches

    @parameterized.expand(
        [
            ("alias_segment_matches_the_raw_value", "/project/<team_id>/insights", "/project/2/insights?tab=1", True),
            ("whole_url_alias_has_no_pattern", "Any Session Recording Route", "/replay/abc", None),
            (
                "a_number_left_by_path_cleaning_matches_any_id",
                "/project/2/dashboard/12",
                "/project/7/dashboard/3",
                True,
            ),
            ("a_word_with_a_digit_is_not_an_id", "/login/google-oauth2/", "/login/github/", False),
        ]
    )
    def test_href_pattern(self, _name: str, cleaned: str, raw: str, matches: bool | None) -> None:
        pattern = href_pattern(cleaned)
        assert (None if pattern is None else bool(re.search(pattern, raw))) is matches
