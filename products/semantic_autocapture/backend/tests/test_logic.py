from datetime import UTC, datetime
from uuid import UUID

from posthog.test.base import BaseTest, ClickhouseTestMixin, _create_event, flush_persons_and_events

from products.semantic_autocapture.backend.facade import api
from products.semantic_autocapture.backend.facade.contracts import SignatureExtractionInput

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

    def _extract(self, min_clicks: int):
        return api.extract_signatures(
            SignatureExtractionInput(
                team_id=self.team.id,
                date_from=datetime(2026, 10, 19, tzinfo=UTC),
                date_to=datetime(2026, 10, 21, tzinfo=UTC),
                min_clicks=min_clicks,
                limit=10,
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

    def test_nearest_data_attribute_wins_and_data_like_text_is_blanked(self) -> None:
        signatures = self._extract(min_clicks=1)

        assert {(s.target_tag, s.data_attr) for s in signatures} == {
            ("button", "invite-member"),
            ("button", "save"),
            ("td", ""),
        }
        save = next(s for s in signatures if s.data_attr == "save")
        assert (save.label, save.path) == ("Save", "/project/:id/insights/abc")
        row = next(s for s in signatures if s.target_tag == "td")
        assert row.label == ""
