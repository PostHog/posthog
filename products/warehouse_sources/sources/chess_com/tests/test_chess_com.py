import json
from datetime import UTC, datetime
from typing import Any

import pytest

from parameterized import parameterized
from requests import HTTPError

from products.warehouse_sources.sources.chess_com._config import ChessComSourceConfig
from products.warehouse_sources.sources.chess_com.chess_com import opaque_key, parse_usernames
from products.warehouse_sources.sources.chess_com.source import ChessComSource
from products.warehouse_sources.sources.sdk.testing import ScriptedResponse, SourceDriver, always, scripted_network

API = "https://api.chess.com/pub"
TEAM_ID = 1
GAME_URL = "https://www.chess.com/game/live/1"
MOVES = "1. e4 {[%clk 0:02:59.9]} 1... e5 {[%clk 0:02:58.1]} 1-0"


def _pgn(white: str, black: str) -> str:
    return "\n".join(
        [
            '[Event "Live Chess"]',
            '[Site "Chess.com"]',
            f'[White "{white}"]',
            f'[Black "{black}"]',
            '[Result "1-0"]',
            '[ECO "C20"]',
            '[WhiteElo "1510"]',
            f'[Termination "{white} won by resignation"]',
            f'[Link "{GAME_URL}"]',
            '[Tournament "https://www.chess.com/tournament/ada-and-grace-arena"]',
            "",
            MOVES,
        ]
    )


def _driver(usernames: str) -> SourceDriver:
    return SourceDriver(ChessComSource(), ChessComSourceConfig(usernames=usernames))


def _game(white: str, black: str, white_result: str, black_result: str) -> dict[str, Any]:
    return {
        "url": GAME_URL,
        "pgn": _pgn(white, black),
        "end_time": 1791288000,
        "time_class": "blitz",
        "time_control": "180+2",
        "rules": "chess",
        "rated": True,
        "accuracies": {"white": 91.5, "black": 80.1},
        "white": {"username": white, "rating": 1510, "result": white_result},
        "black": {"username": black, "rating": 1490, "result": black_result},
    }


class TestChessCom:
    def test_usernames_are_split_lowercased_and_deduplicated(self) -> None:
        assert parse_usernames(" Ada,\ngrace ada\n") == ["ada", "grace"]

    @parameterized.expand(
        [
            ("ab",),
            ("ada lovelace!",),
            ("https://www.chess.com/member/ada",),
            ("",),
            (", ".join(f"player{n}" for n in range(51)),),
        ]
    )
    def test_anything_but_a_username_is_rejected(self, raw: str) -> None:
        with pytest.raises(ValueError):
            parse_usernames(raw)

    @parameterized.expand(
        [
            ("Ada", "grace", "win", "resigned", "white", "win", 1510, 1490, 91.5),
            ("grace", "ADA", "win", "checkmated", "black", "loss", 1490, 1510, 80.1),
            ("ada", "grace", "repetition", "repetition", "white", "draw", 1510, 1490, 91.5),
        ]
    )
    def test_a_game_is_told_from_the_listed_player_side(
        self,
        white: str,
        black: str,
        white_result: str,
        black_result: str,
        color: str,
        outcome: str,
        rating: int,
        opponent_rating: int,
        accuracy: float,
    ) -> None:
        archive = f"{API}/player/ada/games/2026/10"
        result = _driver("ada").run(
            "games",
            [
                ScriptedResponse(json={"archives": [archive]}),
                ScriptedResponse(json={"games": [_game(white, black, white_result, black_result)]}),
            ],
        )

        assert result.raised is None
        assert result.rows == [
            {
                "player_key": opaque_key(TEAM_ID, "ada"),
                "game_key": opaque_key(TEAM_ID, GAME_URL),
                "end_time": datetime.fromtimestamp(1791288000, tz=UTC),
                "time_class": "blitz",
                "time_control": "180+2",
                "rules": "chess",
                "rated": True,
                "color": color,
                "outcome": outcome,
                "result": white_result if color == "white" else black_result,
                "rating": rating,
                "opponent_rating": opponent_rating,
                "accuracy": accuracy,
                "pgn": "\n".join(
                    [
                        '[Event "?"]',
                        '[Site "Chess.com"]',
                        '[White "?"]',
                        '[Black "?"]',
                        '[Result "1-0"]',
                        '[ECO "C20"]',
                        '[WhiteElo "1510"]',
                        "",
                        MOVES,
                    ]
                ),
            }
        ]
        dumped = json.dumps(result.rows, default=str).lower()
        assert "ada" not in dumped and "grace" not in dumped and GAME_URL not in dumped
        assert opaque_key(TEAM_ID, "ada") != opaque_key(TEAM_ID + 1, "ada")

    def test_an_incremental_sync_skips_months_before_the_last_game(self) -> None:
        archives = [f"{API}/player/ada/games/2026/{month}" for month in ("08", "09", "10")]
        result = _driver("ada").run(
            "games",
            [
                ScriptedResponse(json={"archives": archives}),
                ScriptedResponse(json={"games": [_game("ada", "grace", "win", "resigned")]}),
                ScriptedResponse(json={"games": [_game("ada", "grace", "win", "resigned")]}),
            ],
            incremental_field="end_time",
            db_incremental_field_last_value=datetime(2026, 9, 20, tzinfo=UTC),
        )

        assert result.raised is None
        assert len(result.rows) == 2
        assert result.urls == [f"{API}/player/ada/games/archives", *archives[1:]]

    def test_an_unknown_player_does_not_block_the_other_players(self) -> None:
        archive = f"{API}/player/ada/games/2026/10"
        result = _driver("nobody, ada").run(
            "games",
            [
                ScriptedResponse(status=404),
                ScriptedResponse(json={"archives": [archive]}),
                ScriptedResponse(json={"games": [_game("ada", "grace", "win", "resigned")]}),
            ],
        )

        assert result.raised is None
        assert [row["player_key"] for row in result.rows] == [opaque_key(TEAM_ID, "ada")]
        assert result.paths == [
            "/pub/player/nobody/games/archives",
            "/pub/player/ada/games/archives",
            "/pub/player/ada/games/2026/10",
        ]

    def test_ratings_have_one_row_per_game_speed_the_player_has_played(self) -> None:
        stats = {
            "chess_blitz": {
                "last": {"rating": 1510, "date": 1791288000},
                "best": {"rating": 1600},
                "record": {"win": 10, "loss": 4, "draw": 1},
            },
            "tactics": {"highest": {"rating": 2000}},
        }
        result = _driver("ada").run("ratings", [ScriptedResponse(json=stats)])

        assert result.raised is None
        assert result.rows == [
            {
                "player_key": opaque_key(TEAM_ID, "ada"),
                "time_class": "blitz",
                "rating": 1510,
                "best_rating": 1600,
                "wins": 10,
                "losses": 4,
                "draws": 1,
                "last_rated_at": datetime.fromtimestamp(1791288000, tz=UTC),
            }
        ]

    @parameterized.expand(
        [
            (
                "players",
                "",
                {
                    "@id": f"{API}/player/ada",
                    "url": "https://www.chess.com/member/Ada",
                    "username": "ada",
                    "player_id": 41,
                    "name": "Ada Example",
                    "avatar": "https://images.example.com/ada.png",
                    "location": "Example City",
                    "title": "IM",
                    "status": "premium",
                    "country": f"{API}/country/GB",
                    "joined": 1389043258,
                    "last_online": 1791288000,
                    "followers": 17,
                    "league": "Legend",
                    "fide": 2301,
                    "is_streamer": False,
                    "verified": True,
                },
                [
                    {
                        "title": "IM",
                        "status": "premium",
                        "country": "GB",
                        "joined_at": datetime.fromtimestamp(1389043258, tz=UTC),
                        "last_online_at": datetime.fromtimestamp(1791288000, tz=UTC),
                        "followers": 17,
                        "league": "Legend",
                        "fide_rating": 2301,
                        "is_streamer": False,
                        "verified": True,
                    }
                ],
            ),
            (
                "tournaments",
                "/tournaments",
                {
                    "finished": [
                        {
                            "url": "https://www.chess.com/tournament/ada-and-grace-arena",
                            "@id": f"{API}/tournament/ada-and-grace-arena",
                            "wins": 3,
                            "losses": 1,
                            "draws": 2,
                            "points_awarded": 4,
                            "placement": 2,
                            "status": "eliminated",
                            "total_players": 40,
                            "time_class": "blitz",
                            "type": "swiss",
                        }
                    ],
                    "in_progress": [],
                    "registered": [
                        {"@id": f"{API}/tournament/ada-and-grace-arena", "status": "registered"},
                        {"@id": f"{API}/tournament/next-arena", "status": "invited", "type": "arena"},
                    ],
                },
                [
                    {
                        "tournament_key": opaque_key(TEAM_ID, f"{API}/tournament/ada-and-grace-arena"),
                        "state": "finished",
                        "status": "eliminated",
                        "type": "swiss",
                        "time_class": "blitz",
                        "wins": 3,
                        "losses": 1,
                        "draws": 2,
                        "points_awarded": 4,
                        "placement": 2,
                        "total_players": 40,
                    },
                    {
                        "tournament_key": opaque_key(TEAM_ID, f"{API}/tournament/next-arena"),
                        "state": "registered",
                        "status": "invited",
                        "type": "arena",
                        "time_class": None,
                        "wins": None,
                        "losses": None,
                        "draws": None,
                        "points_awarded": None,
                        "placement": None,
                        "total_players": None,
                    },
                ],
            ),
            (
                "team_matches",
                "/matches",
                {
                    "finished": [
                        {
                            "name": "Ada Club vs Grace Club",
                            "url": "https://www.chess.com/club/matches/7",
                            "@id": f"{API}/match/7",
                            "club": f"{API}/club/ada-club",
                            "results": {"played_as_white": "win", "played_as_black": "agreed"},
                            "board": f"{API}/match/7/3",
                        }
                    ],
                    "in_progress": [],
                    "registered": [{"name": "Ada Club vs Others", "@id": f"{API}/match/8"}],
                },
                [
                    {
                        "match_key": opaque_key(TEAM_ID, f"{API}/match/7"),
                        "club_key": opaque_key(TEAM_ID, f"{API}/club/ada-club"),
                        "state": "finished",
                        "result_as_white": "win",
                        "result_as_black": "agreed",
                        "outcome_as_white": "win",
                        "outcome_as_black": "draw",
                    },
                    {
                        "match_key": opaque_key(TEAM_ID, f"{API}/match/8"),
                        "club_key": None,
                        "state": "registered",
                        "result_as_white": None,
                        "result_as_black": None,
                        "outcome_as_white": None,
                        "outcome_as_black": None,
                    },
                ],
            ),
            (
                "clubs",
                "/clubs",
                {
                    "clubs": [
                        {
                            "@id": "https://www.chess.com/club/ada-club",
                            "name": "Ada Club",
                            "last_activity": 1791288000,
                            "icon": "https://images.example.com/ada-club.png",
                            "url": "https://www.chess.com/club/ada-club",
                            "joined": 1389043258,
                        },
                        {"@id": f"{API}/club/ada-club/", "name": "Ada Club", "joined": 1389043258},
                        {"url": "https://www.chess.com/club/grace-club", "name": "Grace Club"},
                        {"name": "Club with no link"},
                    ]
                },
                [
                    {
                        "club_key": opaque_key(TEAM_ID, f"{API}/club/ada-club"),
                        "joined_at": datetime.fromtimestamp(1389043258, tz=UTC),
                        "last_activity_at": datetime.fromtimestamp(1791288000, tz=UTC),
                    },
                    {
                        "club_key": opaque_key(TEAM_ID, f"{API}/club/grace-club"),
                        "joined_at": None,
                        "last_activity_at": None,
                    },
                ],
            ),
        ]
    )
    def test_player_tables_hold_one_row_per_entry_with_no_name_or_link(
        self, endpoint: str, path: str, body: dict[str, Any], expected: list[dict[str, Any]]
    ) -> None:
        result = _driver("nobody, ada").run(endpoint, [ScriptedResponse(status=404), ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.rows == [{"player_key": opaque_key(TEAM_ID, "ada"), **row} for row in expected]
        assert result.paths == [f"/pub/player/nobody{path}", f"/pub/player/ada{path}"]
        values = [value for row in result.rows for key, value in row.items() if not key.endswith("_key")]
        dumped = json.dumps(values, default=str).lower()
        assert "ada" not in dumped and "chess.com" not in dumped and 41 not in values

    def test_leaderboard_players_share_the_key_of_a_listed_player(self) -> None:
        def entry(username: str | None, rank: int) -> dict[str, Any]:
            return {
                "player_id": 41,
                "@id": f"{API}/player/{username}",
                "url": f"https://www.chess.com/member/{username}",
                "username": username,
                "name": "Someone Example",
                "score": 3000 - rank,
                "rank": rank,
                "title": "GM",
                "status": "premium",
                "country": f"{API}/country/XX",
                "win_count": 5,
                "loss_count": 1,
                "draw_count": 0,
                "trend_score": {"direction": 1, "delta": 22},
                "trend_rank": {"direction": -1, "delta": 1},
            }

        body = {"live_blitz": [entry("Ada", 1), entry(None, 2)], "daily": [], "tactics": [entry("grace", 1)]}
        result = _driver("ada").run("leaderboards", [ScriptedResponse(json=body)])

        assert result.raised is None
        assert result.paths == ["/pub/leaderboards"]
        assert [(row["leaderboard"], row["player_key"], row["rank"]) for row in result.rows] == [
            ("live_blitz", opaque_key(TEAM_ID, "ada"), 1),
            ("tactics", opaque_key(TEAM_ID, "grace"), 1),
        ]
        assert result.rows[0] | {"player_key": None} == {
            "leaderboard": "live_blitz",
            "player_key": None,
            "rank": 1,
            "score": 2999,
            "title": "GM",
            "status": "premium",
            "country": "XX",
            "wins": 5,
            "losses": 1,
            "draws": 0,
            "score_trend_direction": 1,
            "score_trend_delta": 22,
            "rank_trend_direction": -1,
            "rank_trend_delta": 1,
        }
        values = [value for row in result.rows for key, value in row.items() if not key.endswith("_key")]
        dumped = json.dumps(values, default=str).lower()
        assert "ada" not in dumped and "grace" not in dumped and "example" not in dumped and 41 not in values

    def test_a_refused_request_fails_the_sync_with_the_status_and_reason(self) -> None:
        result = _driver("ada").run("ratings", [ScriptedResponse(status=403)])

        assert isinstance(result.raised, HTTPError)
        assert str(result.raised) == "403 Client Error: Forbidden"

    @parameterized.expand(
        [
            ({"ada": 200, "grace": 200}, "ada, grace", True, None),
            ({"ada": 200, "grace": 404}, "ada, grace", False, "no player named grace"),
            ({"ada": -1}, "ada", False, "reach Chess.com"),
            ({}, "a!", False, "Not a Chess.com username"),
        ]
    )
    def test_credentials_check_reports_what_to_fix(
        self, statuses: dict[str, int], usernames: str, valid: bool, message: str | None
    ) -> None:
        script = (
            always(ConnectionError("Chess.com is unreachable"))
            if -1 in statuses.values()
            else [ScriptedResponse(status=status) for status in statuses.values()]
        )
        with scripted_network(script) as network:
            result = ChessComSource().validate_credentials(ChessComSourceConfig(usernames=usernames), TEAM_ID)

        assert result[0] is valid
        assert (message is None and result[1] is None) or (message is not None and message in (result[1] or ""))
        assert {request.path for request in network.requests_log} == {
            f"/pub/player/{username}" for username in statuses
        }
