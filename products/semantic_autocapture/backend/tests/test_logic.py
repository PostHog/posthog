from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.hogql.parser import parse_select
from posthog.hogql.property import steps_to_expr
from posthog.hogql.query import execute_hogql_query

from products.semantic_autocapture.backend.facade import api
from products.semantic_autocapture.backend.facade.contracts import (
    ClusterLabel,
    InteractionSignature,
    SignatureExtractionInput,
)
from products.semantic_autocapture.backend.logic.actions import action_step_fields, propose_action

INVITE_BUTTON = (
    'span.LemonButton__content:attr__class="LemonButton__content"nth-child="1"nth-of-type="1"text="Invite member";'
    'button.LemonButton.LemonButton--primary:attr__class="LemonButton LemonButton--primary"'
    'attr__data-attr="invite-member"attr__id="base-ui-:r9fo:"attr_id="base-ui-:r9fo:"nth-child="2"nth-of-type="1";'
    'div.flex.gap-2:attr__class="flex gap-2"nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
# The same button after a re-render: a new generated id, another position, one more class.
INVITE_BUTTON_RERENDERED = (
    'span.LemonButton__content:attr__class="LemonButton__content"nth-child="1"nth-of-type="1"text="Invite member";'
    'button.LemonButton.LemonButton--primary.LemonButton--small:attr__class="LemonButton LemonButton--primary LemonButton--small"'
    'attr__data-attr="invite-member"attr__id="base-ui-:r1ab:"attr_id="base-ui-:r1ab:"nth-child="5"nth-of-type="2";'
    'div.flex:attr__class="flex"nth-child="3"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
SAVE_BUTTON = (
    'button.LemonButton:attr__class="LemonButton"attr__data-attr="save"nth-child="1"nth-of-type="1"text="Save";'
    'div.Scene:attr__class="Scene"attr__data-attr="main-content"nth-child="1"nth-of-type="1";'
    'body:nth-child="2"nth-of-type="1"'
)
MEMBER_ROW_CELL = (
    'td.cell:attr__class="cell"nth-child="1"nth-of-type="1"text="alice@example.com";'
    'tr:nth-child="2"nth-of-type="2";tbody:nth-child="2"nth-of-type="1";'
    'table.LemonTable:attr__class="LemonTable"attr__data-attr="members-table"nth-child="1"nth-of-type="1";'
    'body:nth-child="2"nth-of-type="1"'
)
REFRESH_ICON_BUTTON = (
    'svg.LemonIcon:attr__class="LemonIcon"nth-child="1"nth-of-type="1";'
    'button.CardMeta__refresh.LemonButton.LemonButton--has-icon.gap-1.5:attr__aria-label="Refresh"'
    'attr__class="CardMeta__refresh LemonButton LemonButton--has-icon gap-1.5"attr__data-attr="insight-card-refresh"'
    'attr__title="Refresh the insight"nth-child="1"nth-of-type="1";'
    'div.CardMeta:attr__class="CardMeta"nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
SHOW_MORE_ICON_BUTTON = (
    'button.LemonButton.LemonButton--no-content:attr__class="LemonButton LemonButton--no-content"'
    'attr__title="Show more"attr__type="button"nth-child="1"nth-of-type="1";'
    'td.LemonTable__toggle:attr__class="LemonTable__toggle"nth-child="1"nth-of-type="1";'
    'tr:nth-child="2"nth-of-type="2";body:nth-child="2"nth-of-type="1"'
)
EMAIL_INPUT = (
    'input.LemonInput__input:attr__class="LemonInput__input"attr__id="auth-email"attr__type="email"'
    'attr_id="auth-email"nth-child="1"nth-of-type="1";'
    'span.LemonInput:attr__class="LemonInput"nth-child="1"nth-of-type="1";'
    'form.flex:attr__class="flex"nth-child="2"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
PASSWORD_INPUT = (
    'input.LemonInput__input:attr__class="LemonInput__input"attr__id=":r5:"attr__placeholder="Password"'
    'attr__type="password"attr_id=":r5:"nth-child="1"nth-of-type="1";'
    'span.LemonInput:attr__class="LemonInput"nth-child="2"nth-of-type="2";'
    'form.flex:attr__class="flex"nth-child="2"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
# Nothing to name it by except an id React generated for this render.
UNNAMED_INPUT = (
    'input.LemonInput__input:attr__class="LemonInput__input"attr__id=":r148:"attr__type="search"'
    'attr_id=":r148:"nth-child="1"nth-of-type="1";'
    'span.LemonInput:attr__class="LemonInput"nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
# A textarea's text is what the visitor typed; only its attributes may name it.
COVER_LETTER_TEXTAREA = (
    'textarea.LemonTextArea:attr__class="LemonTextArea"attr__name="cover_letter"nth-child="1"nth-of-type="1"'
    'text="Dear hiring team, I have used PostHog since 2021";'
    'div.Field:attr__class="Field"nth-child="3"nth-of-type="3";body:nth-child="2"nth-of-type="1"'
)
# The icon of a replay control: the button that carries the identifier is five elements up.
SKIP_FORWARD_ICON_BUTTON = (
    'svg.LemonIcon.SeekIcon__icon.SeekIcon__icon--forward:attr__aria-hidden="true"attr__class="LemonIcon SeekIcon__icon SeekIcon__icon--forward"'
    'nth-child="1"nth-of-type="1";'
    'div.SeekIcon:attr__class="SeekIcon"nth-child="1"nth-of-type="1";'
    'span.LemonButton__content:attr__class="LemonButton__content"nth-child="1"nth-of-type="1";'
    'span.LemonButton__chrome:attr__class="LemonButton__chrome"nth-child="1"nth-of-type="1";'
    'button.LemonButton:attr__class="LemonButton"attr__data-attr="seek-skip-forward"attr__type="button"nth-child="4"nth-of-type="4";'
    'div.PlayerControls:attr__class="PlayerControls"nth-child="2"nth-of-type="2";body:nth-child="2"nth-of-type="1"'
)
# A close button that only its modal tells apart from every other close button.
MODAL_CLOSE_BUTTON = (
    'button.LemonButton:attr__aria-label="Close"attr__class="LemonButton"attr__type="button"nth-child="1"nth-of-type="1";'
    'div.LemonModal__header:attr__class="LemonModal__header"nth-child="1"nth-of-type="1";'
    'div.LemonModal__container:attr__class="LemonModal__container"nth-child="1"nth-of-type="1";'
    'div.LemonModal:attr__aria-modal="true"attr__class="LemonModal"attr__data-attr="session-player-modal"'
    'attr__role="dialog"nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
)
# The confirm step of a create dialog: nothing names the dialog but its role.
CREATE_KEY_CONFIRM_BUTTON = (
    'span.LemonButton__content:attr__class="LemonButton__content"nth-child="1"nth-of-type="1"text="Create key";'
    'span.LemonButton__chrome:attr__class="LemonButton__chrome"nth-child="1"nth-of-type="1";'
    'button.LemonButton:attr__class="LemonButton"attr__type="submit"nth-child="2"nth-of-type="2"text="Create key";'
    'footer.LemonModal__footer:attr__class="LemonModal__footer"nth-child="3"nth-of-type="1";'
    'div.LemonModal:attr__aria-modal="true"attr__class="LemonModal"attr__role="dialog"nth-child="1"nth-of-type="1";'
    'body:nth-child="2"nth-of-type="1"'
)


def _date_filter_button(label: str) -> str:
    # The picker's trigger shows the current range, so one control carries a different label per state.
    return (
        f'span.LemonButton__content:attr__class="LemonButton__content"nth-child="1"nth-of-type="1"text="{label}";'
        'button.LemonButton:attr__class="LemonButton"attr__data-attr="date-filter"attr__id="daterange_selector"'
        f'attr__type="button"nth-child="1"nth-of-type="1"text="{label}";'
        'div.flex:attr__class="flex"nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
    )


def _menu_button(data_attr: str, label: str) -> str:
    # A shared identifier whose accessible name is fixed for each row type, so its labels are names, not values.
    return (
        f'button.LemonButton:attr__aria-label="{label}"attr__class="LemonButton"attr__data-attr="{data_attr}"'
        'attr__type="button"nth-child="2"nth-of-type="2";div.flex:attr__class="flex"nth-child="1"nth-of-type="1";'
        'body:nth-child="2"nth-of-type="1"'
    )


def _nav_link(label: str, href: str) -> str:
    return (
        f'a.Link:attr__class="Link"attr__data-attr="nav-item"attr__href="{href}"href="{href}"'
        f'nth-child="1"nth-of-type="1"text="{label}";nav:nth-child="1"nth-of-type="1";body:nth-child="2"nth-of-type="1"'
    )


ALICE = UUID("00000000-0000-0000-0000-00000000000a")
BOB = UUID("00000000-0000-0000-0000-00000000000b")
CLICKED_AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


class TestExtractSignatures(ClickhouseTestMixin, BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.team.path_cleaning_filters = [{"regex": r"/project/\d+", "alias": "/project/:id", "order": 0}]
        self.team.save()
        clicks = [
            (INVITE_BUTTON, "/project/1/settings/members", ALICE),
            (INVITE_BUTTON_RERENDERED, "/project/1/settings/members", BOB),
            (INVITE_BUTTON, "/project/2/settings/members", ALICE),
            (SAVE_BUTTON, "/project/1/insights/abc", ALICE),
            (MEMBER_ROW_CELL, "/project/1/settings/members", BOB),
            (REFRESH_ICON_BUTTON, "/project/1/dashboard/7", ALICE),
            (SHOW_MORE_ICON_BUTTON, "/project/1/settings/members", BOB),
            (EMAIL_INPUT, "/login", ALICE),
            (PASSWORD_INPUT, "/login", ALICE),
            (UNNAMED_INPUT, "/login", BOB),
            (COVER_LETTER_TEXTAREA, "/careers/product-engineer", ALICE),
            (SKIP_FORWARD_ICON_BUTTON, "/project/1/replay/home", BOB),
            (MODAL_CLOSE_BUTTON, "/project/1/replay/home", ALICE),
            (CREATE_KEY_CONFIRM_BUTTON, "/project/1/settings/user-api-keys", BOB),
            (_date_filter_button("Last hour"), "/project/1/activity/events", ALICE),
            (_date_filter_button("Last 7 days"), "/project/1/activity/events", BOB),
            (_date_filter_button("Today"), "/project/1/activity/events", ALICE),
            (_nav_link("Home", "/project/1"), "/project/1/activity/events", BOB),
            (_nav_link("Dashboards", "/project/1/dashboard"), "/project/1/activity/events", BOB),
            (_nav_link("Activity", "/project/1/activity/events"), "/project/1/activity/events", BOB),
            (_menu_button("more-button", "More"), "/project/1/dashboard/7", ALICE),
            (_menu_button("more-button", "Insight options"), "/project/1/dashboard/7", BOB),
            (_menu_button("more-button", "more"), "/project/1/feature_flags", ALICE),
            (_menu_button("row-actions", "Insight options"), "/project/1/dashboard/7", ALICE),
            (_menu_button("row-actions", "Flag options"), "/project/1/feature_flags", BOB),
            (_menu_button("row-actions", "Member options"), "/project/1/settings/members", ALICE),
        ]
        for chain, pathname, person_id in clicks:
            _create_event(
                team=self.team,
                event="$autocapture",
                distinct_id=str(person_id),
                person_id=person_id,
                timestamp=CLICKED_AT,
                elements_chain=chain,
                properties={
                    "$event_type": "click",
                    "$pathname": pathname,
                    "$current_url": f"https://app.example.com{pathname}",
                },
            )
        flush_persons_and_events()

    def _extract(self, min_clicks: int) -> list[InteractionSignature]:
        return api.extract_signatures(
            SignatureExtractionInput(
                team_id=self.team.id,
                date_from=datetime(2026, 10, 19, tzinfo=UTC),
                date_to=datetime(2026, 10, 21, tzinfo=UTC),
                min_clicks=min_clicks,
                limit=50,
            )
        )

    def test_clicks_on_one_button_collapse_across_rerenders_and_project_ids(self) -> None:
        signatures = self._extract(min_clicks=2)

        assert len(signatures) == 1
        invite = signatures[0]
        assert (invite.path, invite.event_type, invite.target_tag, invite.label, invite.data_attr) == (
            "/project/:id/settings/members",
            "click",
            "button",
            "Invite member",
            "invite-member",
        )
        assert (invite.clicks, invite.people) == (3, 2)
        assert invite.sample_url.startswith("https://app.example.com/project/")

    def test_control_scope_reaches_the_click_target_and_the_nearest_named_ancestor_is_kept(self) -> None:
        signatures = self._extract(min_clicks=1)

        assert {
            (s.target_tag, s.data_attr, s.label, s.ancestor) for s in signatures if s.data_attr != "date-filter"
        } == {
            ("button", "invite-member", "Invite member", ""),
            ("button", "save", "Save", ""),
            ("button", "insight-card-refresh", "Refresh", ""),
            ("button", "", "Show more", ""),
            ("td", "", "", "members-table"),
            ("input", "", "auth-email", ""),
            ("input", "", "Password", ""),
            ("input", "", "", ""),
            ("textarea", "", "cover_letter", ""),
            ("button", "seek-skip-forward", "", ""),
            ("button", "", "Close", "session-player-modal"),
            ("button", "", "Create key", "a dialog"),
            ("a", "nav-item", "Home", ""),
            ("a", "nav-item", "Dashboards", ""),
            ("a", "nav-item", "Activity", ""),
            ("button", "more-button", "More", ""),
            ("button", "more-button", "Insight options", ""),
            ("button", "more-button", "more", ""),
            ("button", "row-actions", "Insight options", ""),
            ("button", "row-actions", "Flag options", ""),
            ("button", "row-actions", "Member options", ""),
        }
        date_filters = [s for s in signatures if s.data_attr == "date-filter"]
        assert [(s.clicks, s.label_is_value) for s in date_filters] == [(3, True)]
        assert date_filters[0].label in {"Last hour", "Last 7 days", "Today"}
        save = next(s for s in signatures if s.data_attr == "save")
        assert save.path == "/project/:id/insights/abc"
        refresh = next(s for s in signatures if s.data_attr == "insight-card-refresh")
        assert refresh.path == "/project/:id/dashboard/:id"

    def test_proposed_steps_compiled_as_action_steps_count_their_own_clicks(self) -> None:
        signatures = self._extract(min_clicks=1)
        events = {
            "member_invited": [i for i, s in enumerate(signatures) if s.data_attr == "invite-member"],
            "date_range_changed": [i for i, s in enumerate(signatures) if s.data_attr == "date-filter"],
            "dashboards_opened": [i for i, s in enumerate(signatures) if s.label == "Dashboards"],
            "replay_closed": [i for i, s in enumerate(signatures) if s.ancestor == "session-player-modal"],
            "row_actions_opened": [
                i for i, s in enumerate(signatures) if s.data_attr == "row-actions" and "settings" not in s.path
            ],
        }
        counted = {}
        for name, members in events.items():
            label = ClusterLabel(
                name=name, description="", justification="", confidence=1.0, members=members, rejected=[]
            )
            action = propose_action(label, signatures, ["data-attr"])
            # Action steps are read by attribute, so plain objects stand in for the actions product's step type.
            steps = [SimpleNamespace(**action_step_fields(step)) for step in action.steps]
            condition = steps_to_expr(cast(Any, steps), self.team)
            query = parse_select("SELECT count() FROM events WHERE {condition}", {"condition": condition})
            counted[name] = execute_hogql_query(query, team=self.team).results[0][0]

        assert counted == {name: sum(signatures[i].clicks for i in members) for name, members in events.items()}


def _signature(**overrides: Any) -> InteractionSignature:
    fields: dict[str, Any] = {
        "path": "/project/:id/settings/members",
        "event_type": "click",
        "target_tag": "button",
        "label": "",
        "data_attr": "",
        "ancestor": "",
        "href": "",
        "clicks": 1,
        "people": 1,
        "first_seen": CLICKED_AT,
        "last_seen": CLICKED_AT,
        "sample_chain": "",
        "sample_url": "",
    }
    return InteractionSignature(**{**fields, **overrides})


class TestRenderSignature(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "text_label_and_data_attr",
                {"label": "Invite member", "data_attr": "invite-member", "sample_chain": INVITE_BUTTON},
                'Click button labeled "Invite member" identified as invite-member on page /project/:id/settings/members',
            ),
            (
                "link_with_href",
                {"target_tag": "a", "label": "Continue with Google", "href": "/login/google-oauth2/", "path": "/login"},
                'Click link labeled "Continue with Google" linking to /login/google-oauth2/ on page /login',
            ),
            (
                "class_fallback_skips_the_icon_and_generic_classes",
                {
                    "data_attr": "insight-card-refresh",
                    "sample_chain": REFRESH_ICON_BUTTON,
                    "path": "/project/:id/dashboard/:id",
                },
                "Click button styled as Card Meta refresh identified as insight-card-refresh on page /project/:id/dashboard/:id",
            ),
            (
                "modifier_class_does_not_repeat_its_base_words",
                {
                    "target_tag": "div",
                    "path": "/project/:id/replay/home",
                    "sample_chain": 'div.PlayerSeekbar__sources__item.PlayerSeekbar__sources__item--loaded.ph-no-rageclick:attr__class="x"nth-child="28"nth-of-type="28";div.PlayerSeekbar__sources:attr__class="y"',
                },
                "Click div styled as Player Seekbar sources item loaded on page /project/:id/replay/home",
            ),
            (
                "component_library_class_keeps_its_element_part",
                {
                    "target_tag": "div",
                    "path": "/project/:id/persons/:id",
                    "sample_chain": 'div.LemonTabs__tab-content:attr__class="LemonTabs__tab-content"nth-child="1"nth-of-type="1";li.LemonTabs__tab:attr__role="tab"',
                },
                "Click div styled as tab content on page /project/:id/persons/:id",
            ),
            (
                "class_that_only_repeats_the_tag_is_not_a_label",
                {
                    "event_type": "change",
                    "target_tag": "input",
                    "path": "/project/:id/persons",
                    "sample_chain": 'input.LemonInput__input:attr__class="LemonInput__input"nth-child="2"nth-of-type="1";span.LemonInput.LemonInput--type-search:attr__class="x"',
                },
                "Change input on page /project/:id/persons",
            ),
            (
                "input_named_by_its_type",
                {
                    "event_type": "change",
                    "target_tag": "input",
                    "label": "auth-email",
                    "sample_chain": EMAIL_INPUT,
                    "path": "/login",
                },
                'Change email input labeled "auth-email" on page /login',
            ),
            (
                "a_label_that_is_a_value_reads_as_changing",
                {
                    "label": "Last hour",
                    "label_is_value": True,
                    "data_attr": "date-filter",
                    "path": "/project/:id/activity/events",
                },
                'Click button with a changing label such as "Last hour" identified as date-filter on page /project/:id/activity/events',
            ),
            (
                "class_fallback_walks_down_to_the_clicked_icon_when_the_control_is_generic",
                {
                    "data_attr": "seek-skip-forward",
                    "sample_chain": SKIP_FORWARD_ICON_BUTTON,
                    "path": "/project/:id/replay/home",
                },
                "Click button styled as Seek Icon forward identified as seek-skip-forward on page /project/:id/replay/home",
            ),
            (
                "ancestor_names_the_container_after_the_identifier",
                {
                    "label": "Close",
                    "data_attr": "player-modal-close",
                    "ancestor": "a dialog",
                    "path": "/project/:id/replay/home",
                },
                'Click button labeled "Close" identified as player-modal-close inside a dialog on page /project/:id/replay/home',
            ),
            (
                "nothing_but_tag_and_event_type",
                {"event_type": "change", "target_tag": "div", "path": ""},
                "Change div on an unknown page",
            ),
        ]
    )
    def test_render_signature(self, _name: str, overrides: dict[str, Any], expected: str) -> None:
        assert api.render_signature(_signature(**overrides)) == expected
