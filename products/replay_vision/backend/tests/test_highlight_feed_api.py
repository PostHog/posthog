import uuid
from datetime import datetime, timedelta
from typing import Any

import time_machine
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized

from posthog.api.tagged_item import set_tags_on_object
from posthog.models import PersonalAPIKey, Team, User
from posthog.models.utils import generate_random_token_personal, hash_key_value

from products.experiments.backend.facade.testing import hide_experiment_from_access_filter
from products.replay_vision.backend.api.scanners.highlight_feed import HighlightFeedQuerySerializer
from products.replay_vision.backend.highlight_builds import build_highlight_feed
from products.replay_vision.backend.highlight_rank.taxonomy import ANCHOR_VERSION
from products.replay_vision.backend.models.replay_observation import (
    ObservationStatus,
    ObservationTrigger,
    ReplayObservation,
)
from products.replay_vision.backend.models.replay_observation_feed_impression import ReplayObservationFeedImpression
from products.replay_vision.backend.models.replay_observation_view import ReplayObservationView
from products.replay_vision.backend.models.replay_scanner import ReplayScanner, ScannerModel, ScannerOrigin, ScannerType
from products.replay_vision.backend.tests.helpers import (
    FROZEN_TIME,
    _VisionAPITestCase,
    create_experiment,
    set_rank,
    snapshot_for as _snapshot_for,
)


class TestHighlightFeedQueryValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("empty_scanner_ids", {"scanner_ids": ""}),
            ("not_uuid", {"scanner_ids": "not-a-uuid"}),
            ("bad_scanner_type", {"scanner_type": "nonsense"}),
            ("empty_created_by", {"created_by": ""}),
            ("non_numeric_created_by", {"created_by": "1,alice"}),
            ("limit_too_high", {"limit": "51"}),
            ("limit_zero", {"limit": "0"}),
            ("unknown_category", {"categories": "failure,billing"}),
            ("only_separators", {"categories": ","}),
        ]
    )
    def test_rejects_invalid_query(self, _name: str, params: dict[str, str]) -> None:
        serializer = HighlightFeedQuerySerializer(data=params)
        assert not serializer.is_valid()

    def test_defaults_apply(self) -> None:
        serializer = HighlightFeedQuerySerializer(data={})
        assert serializer.is_valid()
        assert serializer.validated_data["date_from"] == "-7d"
        assert serializer.validated_data["limit"] == 20

    @parameterized.expand(
        [("every_category", "struggle,revenue,failure", None), ("subset", "revenue,failure", ["failure", "revenue"])]
    )
    def test_categories_normalize_to_one_form(self, _name: str, raw: str, expected: list[str] | None) -> None:
        serializer = HighlightFeedQuerySerializer(data={"categories": raw})
        assert serializer.is_valid()
        assert serializer.validated_data["categories"] == expected


@time_machine.travel(FROZEN_TIME, tick=False)
class TestHighlightFeedAPI(_VisionAPITestCase):
    @property
    def feed_url(self) -> str:
        return f"{self.scanners_url}highlight_feed/"

    def _succeeded_observation(
        self,
        scanner: ReplayScanner,
        session_id: str,
        minutes_ago: int,
        scanner_result: dict[str, Any] | None = None,
    ) -> ReplayObservation:
        obs = ReplayObservation.objects.create(
            scanner=scanner,
            session_id=session_id,
            scanner_snapshot=_snapshot_for(scanner),
            triggered_by=ObservationTrigger.SCHEDULE,
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
            scanner_result=scanner_result
            or {
                "model_output": {"scanner_type": "monitor", "verdict": "no", "reasoning": "r", "confidence": 0.5},
                "signals_count": 0,
            },
        )
        # auto_now_add ignores a passed created_at, so stagger recency with an update.
        ReplayObservation.objects.filter(pk=obs.pk).update(created_at=timezone.now() - timedelta(minutes=minutes_ago))
        return obs

    def _monitor_result(self, verdict: str) -> dict[str, Any]:
        return {
            "model_output": {"scanner_type": "monitor", "verdict": verdict, "reasoning": "r", "confidence": 0.9},
            "signals_count": 0,
        }

    def _ranked_observation(
        self,
        scanner: ReplayScanner,
        session_id: str,
        minutes_ago: int,
        category: str = "routine",
        contrast: float = -0.1,
        group: str | None = None,
    ) -> ReplayObservation:
        obs = self._succeeded_observation(scanner, session_id, minutes_ago, self._monitor_result("no"))
        set_rank(obs, category=category, contrast=contrast, group=group)
        return obs

    @parameterized.expand(
        [
            # A feed that empties whenever nothing is wrong reads as broken, so the newest clips still answer.
            ("no_findings", 0, ["unviewed_recent"] * 3),
            ("enough_findings", 4, ["embedding_pick"] * 4),
        ]
    )
    def test_filler_brings_a_thin_feed_up_to_the_floor_and_never_pads_a_full_one(
        self, _name: str, findings: int, expected_kinds: list[str]
    ) -> None:
        scanner = self._create_scanner(name="m")
        # Of 20 ranked rows the top four clear the percentile cut, so only the failures among them are picks.
        for i in range(20):
            self._ranked_observation(
                scanner, f"row-{i}", 10 + i, "failure" if i < findings else "routine", 0.9 - i / 100
            )

        items = self.client.get(f"{self.feed_url}?limit=50").json()["results"]
        self.assertEqual([item["reason"]["kind"] for item in items], expected_kinds)
        self.assertEqual(
            [item["observation"]["session_id"] for item in items], [f"row-{i}" for i in range(len(expected_kinds))]
        )

    def test_filler_the_reader_just_opened_is_not_labeled_new(self) -> None:
        scanner = self._create_scanner(name="m")
        opened = self._ranked_observation(scanner, "opened", 10)
        assert self.client.post(f"{self.observations_url(str(scanner.id))}{opened.id}/viewed/").status_code == 204

        items = self.client.get(self.feed_url).json()["results"]
        self.assertEqual(
            [(item["observation"]["session_id"], item["reason"]["kind"]) for item in items], [("opened", "recent")]
        )

    def test_categories_drop_the_left_out_picks_between_loads(self) -> None:
        scanner = self._create_scanner(name="m")
        # Of 20 ranked rows the top four clear the percentile cut: two failures and two revenue rows.
        rows = []
        for i in range(20):
            category = ("failure", "revenue")[i % 2] if i < 4 else "routine"
            rows.append(self._ranked_observation(scanner, f"row-{i}", 10 + i, category, 0.9 - i / 100))
        self._ranked_observation(scanner, "row-1-failure-copy", 40, "failure", -0.5, group=str(rows[1].id))

        everything = self.client.get(self.feed_url, {"limit": 50}).json()["results"]
        revenue_only = self.client.get(self.feed_url, {"limit": "50", "categories": "revenue"}).json()["results"]

        def picks(items: list[dict]) -> dict[str, int]:
            return {
                item["observation"]["session_id"]: item["reason"]["similar_count"]
                for item in items
                if item["reason"]["kind"] == "embedding_pick"
            }

        assert picks(everything) == {"row-0": 0, "row-1": 1, "row-2": 0, "row-3": 0}
        assert picks(revenue_only) == {"row-1": 0, "row-3": 0}
        # Two picks fall short of the floor, so filler pads the feed without the failures just hidden.
        shown = [item["observation"]["session_id"] for item in revenue_only]
        assert len(shown) >= 3
        assert not {"row-0", "row-2"} & set(shown)

    def test_pages_do_not_shift_when_the_reader_opens_a_card_mid_scroll(self) -> None:
        scanner = self._create_scanner(name="m")
        for i in range(30):
            self._ranked_observation(scanner, f"hit-{i}", 10 + i, "failure" if i < 6 else "routine", 0.9 - i / 100)
        build_highlight_feed(self.team.id, ANCHOR_VERSION)

        first = self.client.get(f"{self.feed_url}?limit=3").json()
        assert first["has_more"] is True
        # Opening the top card would dock it below page two, and a card arriving would push everything down.
        top_id = first["results"][0]["observation"]["id"]
        assert self.client.post(f"{self.observations_url(str(scanner.id))}{top_id}/viewed/").status_code == 204
        self._ranked_observation(scanner, "late-hit", 0, "failure", 1.0)
        # A scan already running at page one, which completes before page two, would also shift it.
        self._ranked_observation(scanner, "finished-late", 12, "failure", 1.0)
        second = self.client.get(self.feed_url, {"limit": 3, "offset": 3, "as_of": first["as_of"]}).json()

        sessions = [item["observation"]["session_id"] for item in first["results"] + second["results"]]
        assert sessions == [f"hit-{i}" for i in range(6)]
        assert second["has_more"] is False

    def test_a_later_page_stays_on_the_build_its_first_page_read(self) -> None:
        scanner = self._create_scanner(name="m")
        for index in range(12):
            self._ranked_observation(scanner, f"row-{index}", 120 + index, "failure", 0.9 - index / 20)
        build_highlight_feed(self.team.id, ANCHOR_VERSION)
        first = self.client.get(self.feed_url, {"limit": "20"}).json()
        # A row that tops the scanner lands, and a later build ranks it.
        with time_machine.travel(timezone.now() + timedelta(seconds=1), tick=False):
            self._ranked_observation(scanner, "late-top", 60, "failure", 1.0)
        later = timezone.now() + timedelta(minutes=1)
        with time_machine.travel(later, tick=False):
            build_highlight_feed(self.team.id, ANCHOR_VERSION)

        def sessions(as_of: datetime) -> list[str]:
            response = self.client.get(self.feed_url, {"limit": "20", "as_of": as_of.isoformat()}).json()
            return [item["observation"]["session_id"] for item in response["results"]]

        assert "late-top" not in sessions(datetime.fromisoformat(first["as_of"]))
        assert "late-top" in sessions(later + timedelta(seconds=1))

    def test_a_build_older_than_the_load_drops_rows_that_left_the_window(self) -> None:
        scanner = self._create_scanner(name="m")
        for index in range(6):
            self._ranked_observation(scanner, f"leaving-{index}", 1430 + index, "failure", 0.9 - index / 100)
            self._ranked_observation(scanner, f"staying-{index}", 60 + index, "failure", 0.5 - index / 100)
        build_highlight_feed(self.team.id, ANCHOR_VERSION)
        built = self.client.get(self.feed_url, {"date_from": "-1d", "limit": "20"}).json()
        assert any(item["observation"]["session_id"].startswith("leaving") for item in built["results"])

        with time_machine.travel(timezone.now() + timedelta(hours=1), tick=False):
            response = self.client.get(self.feed_url, {"date_from": "-1d", "limit": "20"}).json()

        sessions = [item["observation"]["session_id"] for item in response["results"]]
        assert sessions and not any(session.startswith("leaving") for session in sessions)

    def test_a_deleted_observation_leaves_the_stored_picks_before_the_feed_rebuilds(self) -> None:
        scanner = self._create_scanner(name="m")
        for index in range(10):
            self._ranked_observation(scanner, f"s-{index}", 10 + index, "failure", 0.9 - index / 100)
        build_highlight_feed(self.team.id, ANCHOR_VERSION)
        built = self.client.get(self.feed_url, {"date_from": "-1d", "limit": "20"}).json()["results"]
        deleted = built[0]["observation"]
        ReplayObservation.objects.filter(id=deleted["id"]).delete()

        # The first slot is where the deleted pick ranked, so a stored entry left in place empties the page.
        response = self.client.get(self.feed_url, {"date_from": "-1d", "limit": "1"}).json()["results"]

        assert [item["observation"]["id"] for item in response] == [built[1]["observation"]["id"]]

    def test_an_embedding_pick_counts_its_hidden_duplicates(self) -> None:
        scanner = self._create_scanner(name="m")
        oldest = self._ranked_observation(scanner, "oldest-failure", 500, "failure", 0.9)
        # A copy of the pick that scores below the cut still makes the group bigger.
        self._ranked_observation(scanner, "copy", 400, "failure", -0.5, group=str(oldest.id))
        for index in range(10):
            self._ranked_observation(scanner, f"routine-{index}", index)
        # A row outside the reader's scanner selection never counts, even under the same group id.
        other = self._create_scanner(name="other")
        self._ranked_observation(other, "elsewhere", 300, "failure", 0.9, group=str(oldest.id))

        items = self.client.get(self.feed_url, {"scanner_ids": str(scanner.id)}).json()["results"]
        picks = [item for item in items if item["reason"]["kind"] == "embedding_pick"]
        self.assertEqual([item["observation"]["session_id"] for item in picks], ["oldest-failure"])
        self.assertEqual(picks[0]["reason"]["similar_count"], 1)
        self.assertEqual(picks[0]["reason"]["affected_people"], 2)
        self.assertEqual(picks[0]["reason"]["highlight_category"], "failure")

    def test_a_thin_embedding_feed_pads_by_group_and_never_pads_with_a_copy_of_a_pick(self) -> None:
        scanner = self._create_scanner(name="m")
        root = self._ranked_observation(scanner, "pick", 500, "failure", 0.9)
        # Two copies of the one finding: one above the cut, one newest of all and below it.
        self._ranked_observation(scanner, "copy-above", 400, "failure", 0.8, group=str(root.id))
        self._ranked_observation(scanner, "copy-newest", 0, "failure", -0.9, group=str(root.id))
        for index in range(10):
            self._ranked_observation(scanner, f"routine-{index}", 10 + index)

        items = self.client.get(self.feed_url).json()["results"]
        sessions = [item["observation"]["session_id"] for item in items]
        self.assertEqual(sessions[0], "pick")
        self.assertEqual(len(sessions), 3)
        self.assertNotIn("copy-above", sessions)
        self.assertNotIn("copy-newest", sessions)

    def test_the_pick_cap_keeps_every_scanners_best_before_a_busy_scanners_next(self) -> None:
        busy = self._create_scanner(name="busy")
        quiet = self._create_scanner(name="quiet")
        for scanner, prefix, top in ((busy, "busy", 0.9), (quiet, "quiet", 0.3)):
            for index in range(12):
                obs = self._succeeded_observation(scanner, f"{prefix}-{index}", index, self._monitor_result("yes"))
                set_rank(obs, category="failure", contrast=top - index / 100, group=None)

        with patch("products.replay_vision.backend.highlight_feed_page.HIGHLIGHT_FEED_CANDIDATE_CAP", 2):
            items = self.client.get(self.feed_url).json()["results"]
        picked = {item["observation"]["session_id"] for item in items if item["reason"]["kind"] == "embedding_pick"}
        self.assertEqual(picked, {"busy-0", "quiet-0"})

    @parameterized.expand(
        [
            ("group_limit", 3, 4),
            # The bounded fetch holds only copies, so the other finding needs the unbounded retry.
            ("bounded_fetch_full_of_copies", 1, 2),
        ]
    )
    def test_a_duplicate_group_cannot_fill_the_pick_cap(self, _name: str, group_candidates: int, cap: int) -> None:
        scanner = self._create_scanner(name="m")
        root_id: str | None = None
        # Of 30 rows only the top six clear the percentile cut: five copies of one finding, then one other finding.
        for index in range(30):
            obs = self._succeeded_observation(scanner, f"row-{index}", index, self._monitor_result("yes"))
            set_rank(obs, category="failure", contrast=1 - index / 100, group=root_id if 0 < index < 5 else None)
            root_id = root_id or str(obs.id)

        with (
            patch("products.replay_vision.backend.highlight_feed_page.HIGHLIGHT_FEED_CANDIDATE_CAP", cap),
            patch(
                "products.replay_vision.backend.highlight_rank.feed_selection.HIGHLIGHT_PICK_GROUP_CANDIDATES",
                group_candidates,
            ),
        ):
            items = self.client.get(self.feed_url).json()["results"]
        picked = {item["observation"]["session_id"] for item in items if item["reason"]["kind"] == "embedding_pick"}
        self.assertIn("row-5", picked)

    def test_impressions_lower_an_embedding_pick_only_after_the_load_that_showed_it(self) -> None:
        scanner = self._create_scanner(name="m")
        rows = {}
        for index in range(10):
            obs = self._succeeded_observation(scanner, f"s-{index}", 10 + index, self._monitor_result("no"))
            # The top two contrasts clear the top-fifth cut; the rest are the scanner's baseline.
            category = "failure" if index < 2 else "routine"
            set_rank(obs, category=category, contrast=0.5 - index * 0.01, group=None)
            rows[f"s-{index}"] = obs
        other_team = Team.objects.create(organization=self.organization, name="other")
        foreign = ReplayObservation.objects.create(
            team=other_team,
            scanner=ReplayScanner.objects.create(
                team=other_team,
                name="theirs",
                scanner_type=ScannerType.MONITOR,
                scanner_config={"prompt": "p"},
                model=ScannerModel.GEMINI_3_8_FLASH,
            ),
            session_id="foreign",
            status=ObservationStatus.SUCCEEDED,
            completed_at=timezone.now(),
        )
        load = uuid.uuid4()

        def load_picks(**params: str) -> tuple[list[str], str]:
            body = self.client.get(self.feed_url, params).json()
            picks = [
                item["observation"]["session_id"]
                for item in body["results"]
                if item["reason"]["kind"] == "embedding_pick"
            ]
            return picks, body["as_of"]

        picks, as_of = load_picks()
        assert picks == ["s-0", "s-1"]
        with time_machine.travel(timezone.now() + timedelta(seconds=1), tick=False):
            for _ in range(2):
                # The same load reporting twice, as a tab hidden and shown again does, counts once.
                resp = self.client.post(
                    f"{self.scanners_url}highlight_feed_impressions/",
                    {"feed_load_id": str(load), "observation_ids": [str(rows["s-0"].id), str(foreign.id)]},
                    format="json",
                )
                assert resp.status_code == 204, resp.content
            assert ReplayObservationFeedImpression.objects.for_team(self.team.id).get().shown_count == 1
            assert not ReplayObservationFeedImpression.objects.for_team(other_team.id).exists()

            # A later page of the same load ranks as of its first page, before the impression.
            assert load_picks(as_of=as_of)[0] == ["s-0", "s-1"]
            assert load_picks()[0] == ["s-1", "s-0"]

    def test_going_back_to_the_feed_twice_keeps_an_opened_pick_until_the_seen_grace_ends(self) -> None:
        scanner = self._create_scanner(name="m")
        rows = {}
        for index in range(10):
            obs = self._succeeded_observation(scanner, f"s-{index}", 10 + index, self._monitor_result("no"))
            category = "failure" if index < 2 else "routine"
            set_rank(obs, category=category, contrast=0.5 - index * 0.01, group=None)
            rows[f"s-{index}"] = obs
        seen = [str(rows["s-0"].id), str(rows["s-1"].id)]

        def load_and_show() -> list[str]:
            items = self.client.get(self.feed_url).json()["results"]
            resp = self.client.post(
                f"{self.scanners_url}highlight_feed_impressions/",
                {"feed_load_id": str(uuid.uuid4()), "observation_ids": seen},
                format="json",
            )
            assert resp.status_code == 204, resp.content
            return [item["observation"]["session_id"] for item in items if item["reason"]["kind"] == "embedding_pick"]

        assert load_and_show() == ["s-0", "s-1"]
        viewed_url = f"{self.observations_url(str(scanner.id))}{rows['s-0'].id}/viewed/"
        assert self.client.post(viewed_url).status_code == 204
        assert load_and_show() == ["s-0", "s-1"]
        assert load_and_show() == ["s-0", "s-1"]
        ReplayObservationView.objects.for_team(self.team.id).update(created_at=timezone.now() - timedelta(hours=2))
        assert load_and_show() == ["s-1", "s-0"]

    def test_window_type_filter_and_limit(self) -> None:
        monitor = self._create_scanner(name="m")
        summarizer = self._create_scanner(
            name="sum", scanner_type=ScannerType.SUMMARIZER, scanner_config={"prompt": "p", "length": "short"}
        )
        inline_monitor = self._create_scanner(name="one-off", origin=ScannerOrigin.INLINE, inline_key="one-off")
        self._succeeded_observation(monitor, "in-window", 60, self._monitor_result("no"))
        old = self._succeeded_observation(monitor, "too-old", 1, self._monitor_result("yes"))
        ReplayObservation.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=10))
        self._succeeded_observation(
            summarizer,
            "summary",
            5,
            {
                "model_output": {"scanner_type": "summarizer", "title": "t", "summary": "s", "confidence": 0.9},
                "signals_count": 0,
            },
        )

        self._succeeded_observation(inline_monitor, "inline", 90, self._monitor_result("no"))

        resp = self.client.get(self.feed_url)
        sessions = [item["observation"]["session_id"] for item in resp.json()["results"]]
        self.assertEqual(sessions, ["summary", "in-window", "inline"])

        resp = self.client.get(f"{self.feed_url}?date_from=-30d&scanner_type=monitor")
        sessions = [item["observation"]["session_id"] for item in resp.json()["results"]]
        self.assertEqual(sessions, ["in-window", "inline", "too-old"])

        resp = self.client.get(f"{self.feed_url}?limit=1")
        self.assertEqual(len(resp.json()["results"]), 1)

    def test_scanner_ids_filter_restricts_between_readable_scanners(self) -> None:
        wanted = self._create_scanner(name="wanted")
        other = self._create_scanner(name="other")
        self._succeeded_observation(wanted, "wanted-sess", 30, self._monitor_result("no"))
        # The other scanner holds a pick, so the filter has to reach the pick query as well as the filler.
        for index in range(10):
            self._ranked_observation(
                other, f"other-{index}", index, "failure" if index == 0 else "routine", 0.9 - index / 100
            )

        resp = self.client.get(f"{self.feed_url}?scanner_ids={wanted.id}")
        self.assertEqual(
            [item["observation"]["session_id"] for item in resp.json()["results"]],
            ["wanted-sess"],
        )
        # The counts follow the same filter, so a scanner's view never reports another scanner's work.
        body = resp.json()
        self.assertEqual((body["highlight_count"], body["highlight_counts_by_scanner"]), (0, {}))
        body = self.client.get(self.feed_url).json()
        self.assertEqual((body["highlight_count"], body["highlight_counts_by_scanner"]), (1, {str(other.id): 1}))

    def test_date_to_excludes_newer_observations(self) -> None:
        scanner = self._create_scanner(name="m")
        self._succeeded_observation(scanner, "inside", 120, self._monitor_result("no"))
        self._succeeded_observation(scanner, "after-cutoff", 1, self._monitor_result("no"))
        cutoff = (timezone.now() - timedelta(minutes=60)).isoformat()

        resp = self.client.get(self.feed_url, {"date_to": cutoff})
        self.assertEqual(
            [item["observation"]["session_id"] for item in resp.json()["results"]],
            ["inside"],
        )

    @parameterized.expand(
        [
            ("wider_than_the_maximum", "-365d", "at most"),
            ("unparseable", "yesterday-ish", "Unrecognized date"),
        ]
    )
    def test_invalid_window_is_rejected(self, _name: str, date_from: str, message: str) -> None:
        resp = self.client.get(self.feed_url, {"date_from": date_from})
        self.assertEqual(resp.status_code, 400, resp.json())
        self.assertIn(message, resp.json()["detail"])

    def test_personal_api_key_needs_both_read_scopes(self) -> None:
        scanner = self._create_scanner(name="m")
        self._succeeded_observation(scanner, "scoped-sess", 1, self._monitor_result("no"))
        value = generate_random_token_personal()
        key = PersonalAPIKey.objects.create(
            label="feed-scope-test",
            user=self.user,
            secure_value=hash_key_value(value),
            scopes=["replay_scanner:read"],
        )

        denied = self.client.get(self.feed_url, HTTP_AUTHORIZATION=f"Bearer {value}")
        self.assertEqual(denied.status_code, 403, denied.json())

        key.scopes = ["replay_scanner:read", "session_recording:read"]
        key.save()
        allowed = self.client.get(self.feed_url, HTTP_AUTHORIZATION=f"Bearer {value}")
        self.assertEqual(allowed.status_code, 200, allowed.json())
        self.assertEqual(allowed.json()["results"][0]["observation"]["session_id"], "scoped-sess")

    def test_tag_filter_follows_current_scanner_tags_not_the_snapshot(self) -> None:
        # Snapshots freeze config at scan time and never carried tags, so a retag has to take effect
        # on existing observations immediately.
        tagged = self._create_scanner(name="tagged")
        untagged = self._create_scanner(name="untagged")
        self._succeeded_observation(tagged, "tagged-sess", 10, self._monitor_result("no"))
        self._succeeded_observation(untagged, "untagged-sess", 5, self._monitor_result("no"))
        set_tags_on_object(["checkout"], tagged)

        resp = self.client.get(f"{self.feed_url}?tags=checkout")
        self.assertEqual([i["observation"]["session_id"] for i in resp.json()["results"]], ["tagged-sess"])

    def test_created_by_filter_keeps_only_the_named_creators_scanners(self) -> None:
        creator = User.objects.create_and_join(self.organization, "creator@example.com", "pw")
        mine = self._create_scanner(name="mine", created_by=creator)
        theirs = self._create_scanner(name="theirs", created_by=self.user)
        orphan = self._create_scanner(name="orphan", created_by=None)
        self._succeeded_observation(mine, "mine-sess", 10, self._monitor_result("no"))
        self._succeeded_observation(theirs, "theirs-sess", 5, self._monitor_result("no"))
        self._succeeded_observation(orphan, "orphan-sess", 1, self._monitor_result("no"))

        resp = self.client.get(f"{self.feed_url}?created_by={creator.id}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([i["observation"]["session_id"] for i in resp.json()["results"]], ["mine-sess"])

    def test_malformed_scanner_result_ranks_by_recency_instead_of_500(self) -> None:
        scanner = self._create_scanner(name="m")
        self._succeeded_observation(scanner, "broken", 1, {"model_output": "not-a-dict"})
        resp = self.client.get(self.feed_url)
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["results"][0]["reason"]["kind"], "unviewed_recent")

    def test_a_scope_with_no_readable_scanner_returns_an_empty_feed(self) -> None:
        hidden = self._create_scanner(name="hidden")
        self._succeeded_observation(hidden, "hidden-sess", 1, self._monitor_result("no"))
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.filter_queryset_by_access_level",
            side_effect=lambda qs, **_: qs.none() if qs.model is ReplayScanner else qs,
        ):
            resp = self.client.get(self.feed_url)
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual(resp.json()["results"], [])

    def test_unreadable_and_cross_team_scanners_are_dropped_silently(self) -> None:
        visible = self._create_scanner(name="visible")
        hidden = self._create_scanner(name="hidden")
        self._succeeded_observation(visible, "visible-sess", 1, self._monitor_result("no"))
        self._succeeded_observation(hidden, "hidden-sess", 1, self._monitor_result("no"))
        other_team = Team.objects.create(organization=self.organization, name="other")
        foreign = ReplayScanner.objects.create(
            team=other_team,
            name="foreign",
            scanner_type=ScannerType.MONITOR,
            scanner_config={"prompt": "p"},
            model=ScannerModel.GEMINI_3_8_FLASH,
        )
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.filter_queryset_by_access_level",
            side_effect=lambda qs, **_: qs.exclude(pk=hidden.pk) if qs.model is ReplayScanner else qs,
        ):
            resp = self.client.get(f"{self.feed_url}?scanner_ids={visible.id},{hidden.id},{foreign.id}")
        self.assertEqual(resp.status_code, 200, resp.json())
        self.assertEqual([item["observation"]["session_id"] for item in resp.json()["results"]], ["visible-sess"])

    def test_restricted_snapshot_rows_are_excluded(self) -> None:
        experiment = create_experiment(self.team, "restricted-flag")
        scanner = self._create_scanner(name="retargeted", experiment_targeting={"experiment_id": experiment.id})
        self._succeeded_observation(scanner, "restricted-sess", 1, self._monitor_result("yes"))
        self._succeeded_observation(scanner, "restricted-sess-2", 2, self._monitor_result("yes"))
        scanner.experiment_targeting = None
        scanner.save()
        self._succeeded_observation(scanner, "open-sess", 3, self._monitor_result("no"))
        self._succeeded_observation(scanner, "open-sess-2", 4, self._monitor_result("no"))

        # The restricted rows are the newest, so the access gate has to run before the filler's limit.
        with hide_experiment_from_access_filter(experiment.id):
            resp = self.client.get(self.feed_url)
        self.assertEqual(
            sorted(item["observation"]["session_id"] for item in resp.json()["results"]), ["open-sess", "open-sess-2"]
        )

    def test_restricted_picks_never_take_a_page_slot(self) -> None:
        experiment = create_experiment(self.team, "restricted-picks-flag")
        restricted = self._create_scanner(name="restricted", experiment_targeting={"experiment_id": experiment.id})
        open_scanner = self._create_scanner(name="open")
        for index in range(10):
            obs = self._succeeded_observation(restricted, f"restricted-{index}", index, self._monitor_result("yes"))
            set_rank(obs, category="failure", contrast=index / 10, group=None)
            obs = self._succeeded_observation(open_scanner, f"open-{index}", index, self._monitor_result("yes"))
            set_rank(obs, category="struggle", contrast=index / 10, group=None)
        restricted.experiment_targeting = None
        restricted.save()

        # The restricted picks outscore the open ones, so a page of two holds them unless the picks drop them first.
        with hide_experiment_from_access_filter(experiment.id):
            resp = self.client.get(self.feed_url, {"limit": 2})
        self.assertEqual(
            sorted(item["observation"]["session_id"] for item in resp.json()["results"]), ["open-8", "open-9"]
        )
        # The counts take the same access gate, so a hidden scanner's id never reaches the viewer.
        self.assertNotIn(str(restricted.id), resp.json()["highlight_counts_by_scanner"])

    def test_a_later_page_drops_rows_the_viewer_lost_access_to_after_the_first(self) -> None:
        experiment = create_experiment(self.team, "revoked-flag")
        scanner = self._create_scanner(name="retargeted", experiment_targeting={"experiment_id": experiment.id})
        for index in range(12):
            obs = self._succeeded_observation(scanner, f"sess-{index}", index, self._monitor_result("yes"))
            set_rank(obs, category="failure", contrast=index / 10, group=None)
        scanner.experiment_targeting = None
        scanner.save()

        build_highlight_feed(self.team.id, ANCHOR_VERSION)
        first = self.client.get(self.feed_url, {"limit": 1}).json()
        self.assertEqual(len(first["results"]), 1)
        # The second page reads the same build as the first, so access has to be checked again on the page itself.
        with hide_experiment_from_access_filter(experiment.id):
            second = self.client.get(self.feed_url, {"limit": 5, "offset": 1, "as_of": first["as_of"]}).json()
        self.assertEqual(second["results"], [])
        self.assertEqual((second["highlight_count"], second["highlight_counts_by_scanner"]), (0, {}))

    def test_not_useful_hides_a_row_for_that_user_only_until_undone(self) -> None:
        scanner = self._create_scanner(name="m")
        dismissed = self._succeeded_observation(scanner, "dismissed-sess", 1, self._monitor_result("yes"))
        self._succeeded_observation(scanner, "kept-sess", 2, self._monitor_result("yes"))
        dismissal_url = f"/api/projects/{self.team.id}/vision/observations/{dismissed.id}/feed_dismissal/"

        def feed_sessions() -> list[str]:
            return [item["observation"]["session_id"] for item in self.client.get(self.feed_url).json()["results"]]

        self.assertEqual(self.client.post(dismissal_url, {"reason": "nonsense"}).status_code, 400)
        self.assertEqual(self.client.post(dismissal_url, {"reason": "already_known"}).status_code, 204)
        self.assertEqual(feed_sessions(), ["kept-sess"])

        other = User.objects.create_and_join(self.organization, "other@example.com", None)
        self.client.force_login(other)
        self.assertEqual(sorted(feed_sessions()), ["dismissed-sess", "kept-sess"])

        self.client.force_login(self.user)
        self.assertEqual(self.client.delete(dismissal_url).status_code, 204)
        self.assertEqual(sorted(feed_sessions()), ["dismissed-sess", "kept-sess"])

    def test_requires_session_recording_read(self) -> None:
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            return_value=False,
        ):
            resp = self.client.get(self.feed_url)
        self.assertEqual(resp.status_code, 403, resp.json())

    def test_query_count_stays_flat_as_data_grows(self) -> None:
        scanner = self._create_scanner(name="m")
        # Enough rows to fill the feed's floor, so both samples skip the extra query a thin feed makes for filler.
        for i in range(3):
            self._succeeded_observation(scanner, f"s-0-{i}", i + 1, self._monitor_result("no"))
        self.client.get(self.feed_url)  # warm request-scoped caches
        with CaptureQueriesContext(connection) as one:
            self.assertEqual(self.client.get(self.feed_url).status_code, 200)
        for i in range(1, 6):
            other = self._create_scanner(name=f"m{i}")
            self._succeeded_observation(other, f"s-{i}", i, self._monitor_result("yes"))
        self.client.get(self.feed_url)
        with CaptureQueriesContext(connection) as six:
            self.assertEqual(self.client.get(self.feed_url).status_code, 200)
        self.assertEqual(len(one.captured_queries), len(six.captured_queries))
