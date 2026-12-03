from django.test import SimpleTestCase

from parameterized import parameterized

from products.signals.backend.scout_harness.tools.replay_links import replay_session_ids

_SESSION = "0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"
_MALFORMED_SESSION = "0190a1b2-c3d4-7e5f-8a9b-1234-0c1d2e3f4a5b"


class TestReplaySessionIds(SimpleTestCase):
    @parameterized.expand(
        [
            ("markdown_link", [f"[moment](https://us.example.com/project/2/replay/{_SESSION}?t=78)"], [_SESSION]),
            (
                "malformed_id_is_kept_whole",
                [f"[moment](/project/2/replay/{_MALFORMED_SESSION}?t=9)"],
                [_MALFORMED_SESSION],
            ),
            ("bare_url_ends_a_sentence", [f"See https://us.example.com/project/2/replay/{_SESSION}."], [_SESSION]),
            ("other_project", [f"[moment](/project/3/replay/{_SESSION})"], []),
            (
                "replay_routes",
                ["[a](/project/2/replay/home) [b](/project/2/replay/playlists/abc12) /project/2/replay/settings?x=1"],
                [],
            ),
            (
                "repeats_and_blank_texts",
                [None, f"/project/2/replay/{_SESSION}#x", "", f"[again](/project/2/replay/{_SESSION})"],
                [_SESSION],
            ),
        ]
    )
    def test_finds_the_session_ids_of_single_recording_links(
        self, _name: str, texts: list[str | None], expected: list[str]
    ) -> None:
        assert replay_session_ids(2, texts) == expected
