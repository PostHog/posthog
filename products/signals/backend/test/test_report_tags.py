import uuid

import pytest
from posthog.test.base import BaseTest

from django.test import SimpleTestCase

from parameterized import parameterized

from posthog.models import Team

from products.signals.backend.models import SignalReport
from products.signals.backend.report_tags import (
    MAX_REFERENCE_TAGS,
    REFERENCE_TAG_TYPES,
    coerce_report_tags,
    reference_tag,
    research_report_tags,
    set_report_tags,
    team_tag_vocabulary,
    union_report_tags,
)

ACCOUNT = "ref-account-0b1e2f6a-9c3d-4e5f-8a7b-6c5d4e3f2a1b"
OTHER_ACCOUNT = "ref-account-5f4e3d2c-1b0a-4f9e-8d7c-6b5a4f3e2d1c"
FULL_REFERENCES = [f"ref-account-{uuid.UUID(int=i)}" for i in range(MAX_REFERENCE_TAGS)]


class TestSetReportTags(BaseTest):
    def setUp(self):
        super().setUp()
        self.report = SignalReport.objects.create(team=self.team, tags=["billing", "api"])

    @parameterized.expand(
        [
            ("omitted_keeps_the_set", None, False, ["billing", "api"]),
            ("list_replaces_the_set", ["Cost Spike", "cost_spike", "web"], True, ["cost-spike", "web"]),
            ("empty_list_clears_the_set", [], True, []),
            ("same_set_writes_nothing", ["billing", "API"], False, ["billing", "api"]),
        ]
    )
    def test_set_report_tags(self, _name: str, tags: list[str] | None, changed: bool, expected: list[str]):
        assert set_report_tags(self.report, tags) is changed

        self.report.refresh_from_db()
        assert self.report.tags == expected

    @parameterized.expand(
        [
            ("too_many", [f"tag-{i}" for i in range(SignalReport.MAX_TAGS + 1)]),
            ("empty_after_normalization", ["!!!"]),
            ("too_long", ["x" * (SignalReport.MAX_TAG_LENGTH + 1)]),
        ]
    )
    def test_invalid_tags_are_rejected_and_keep_the_set(self, _name: str, tags: list[str]):
        with pytest.raises(ValueError):
            set_report_tags(self.report, tags)

        self.report.refresh_from_db()
        assert self.report.tags == ["billing", "api"]

    @parameterized.expand(
        [
            ("replace_without_it", ["web"], ["web", ACCOUNT]),
            ("empty_list", [], [ACCOUNT]),
            ("adds_another", ["web", OTHER_ACCOUNT], ["web", OTHER_ACCOUNT, ACCOUNT]),
        ]
    )
    def test_replace_keeps_stored_reference_tags(self, _name: str, tags: list[str], expected: list[str]):
        report = SignalReport.objects.create(team=self.team, tags=["billing", ACCOUNT])

        assert set_report_tags(report, tags) is True

        report.refresh_from_db()
        assert report.tags == expected

    @parameterized.expand(
        [
            ("passes_the_tag_cap", [ACCOUNT], [f"tag-{i}" for i in range(SignalReport.MAX_TAGS)]),
            ("passes_the_reference_tag_limit", FULL_REFERENCES, [ACCOUNT]),
        ]
    )
    def test_kept_reference_tags_count_toward_the_limits(self, _name: str, stored: list[str], tags: list[str]):
        report = SignalReport.objects.create(team=self.team, tags=stored)

        with pytest.raises(ValueError, match="reference tags"):
            set_report_tags(report, tags)

        report.refresh_from_db()
        assert report.tags == stored

    def test_a_report_full_of_reference_tags_still_takes_free_form_tags(self):
        report = SignalReport.objects.create(team=self.team, tags=FULL_REFERENCES)
        free_form = [f"tag-{i}" for i in range(SignalReport.MAX_TAGS - MAX_REFERENCE_TAGS)]

        assert set_report_tags(report, free_form) is True

        report.refresh_from_db()
        assert report.tags == [*free_form, *FULL_REFERENCES]


class TestUnionReportTags(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "keeps_first_seen_order_and_caps_the_count",
                [f"own-{i}" for i in range(8)],
                ["own-0", "src-a", "src-b", "src-c"],
                [*(f"own-{i}" for i in range(8)), "src-a", "src-b"],
            ),
            (
                "cuts_free_form_tags_before_reference_tags",
                [f"own-{i}" for i in range(SignalReport.MAX_TAGS)],
                [ACCOUNT],
                [*(f"own-{i}" for i in range(SignalReport.MAX_TAGS - 1)), ACCOUNT],
            ),
            (
                "keeps_the_first_reference_tags_up_to_the_limit",
                FULL_REFERENCES,
                [ACCOUNT, "src-a"],
                [*FULL_REFERENCES, "src-a"],
            ),
        ]
    )
    def test_union(self, _name: str, survivor: list[str], source: list[str], expected: list[str]):
        assert union_report_tags(survivor, source) == expected


class TestCoerceReportTags(SimpleTestCase):
    @parameterized.expand(
        [
            ("normalizes_and_dedupes", ["Cost Spike", "cost_spike", "web"], ["cost-spike", "web"]),
            ("drops_invalid_entries", ["!!!", "x" * (SignalReport.MAX_TAG_LENGTH + 1), 7, None, "api"], ["api"]),
            (
                "keeps_the_first_entries_up_to_the_cap",
                [f"tag-{i}" for i in range(SignalReport.MAX_TAGS + 2)],
                [f"tag-{i}" for i in range(SignalReport.MAX_TAGS)],
            ),
        ]
    )
    def test_coerce_report_tags_never_raises(self, _name: str, tags: list, expected: list[str]):
        assert coerce_report_tags(tags) == expected


class TestResearchReportTags(SimpleTestCase):
    @parameterized.expand(
        [
            ("keeps_stored_reference_tags", ["billing", ACCOUNT], ["web"], ["web", ACCOUNT]),
            ("drops_reference_tags_from_the_output", ["billing"], ["web", OTHER_ACCOUNT], ["web"]),
            (
                "cuts_the_output_to_fit_the_stored_reference_tags",
                [ACCOUNT],
                [f"tag-{i}" for i in range(SignalReport.MAX_TAGS)],
                [*(f"tag-{i}" for i in range(SignalReport.MAX_TAGS - 1)), ACCOUNT],
            ),
        ]
    )
    def test_research_report_tags(self, _name: str, stored: list[str], output: list, expected: list[str]):
        assert research_report_tags(stored, output) == expected


class TestReferenceTag(SimpleTestCase):
    @parameterized.expand(
        [
            ("uuid_string", "0B1E2F6A-9C3D-4E5F-8A7B-6C5D4E3F2A1B", ACCOUNT),
            ("uuid_object", uuid.UUID("0b1e2f6a-9c3d-4e5f-8a7b-6c5d4e3f2a1b"), ACCOUNT),
        ]
    )
    def test_builds_the_tag(self, _name: str, object_id: str | uuid.UUID, expected: str):
        assert reference_tag("account", object_id) == expected

    @parameterized.expand(
        [
            ("unknown_type", "dashboard", "0b1e2f6a-9c3d-4e5f-8a7b-6c5d4e3f2a1b"),
            ("id_not_a_uuid", "account", "42"),
        ]
    )
    def test_rejects_an_unknown_type_or_a_bad_id(self, _name: str, type_name: str, object_id: str):
        with pytest.raises(ValueError):
            reference_tag(type_name, object_id)

    def test_every_type_fits_the_tag_length_limit(self):
        longest_id = {"account": "0b1e2f6a-9c3d-4e5f-8a7b-6c5d4e3f2a1b"}
        for type_name in REFERENCE_TAG_TYPES:
            with self.subTest(type_name=type_name):
                assert len(reference_tag(type_name, longest_id[type_name])) <= SignalReport.MAX_TAG_LENGTH


class TestTeamTagVocabulary(BaseTest):
    def test_counts_tags_on_live_reports_most_used_first(self):
        SignalReport.objects.create(team=self.team, tags=["billing", "api", ACCOUNT])
        SignalReport.objects.create(team=self.team, tags=["api", ACCOUNT])
        SignalReport.objects.create(team=self.team, tags=[ACCOUNT])
        SignalReport.objects.create(team=self.team, tags=["web"], status=SignalReport.Status.DELETED)
        SignalReport.objects.create(team=Team.objects.create(organization=self.organization), tags=["web"])

        assert team_tag_vocabulary(self.team.id) == ["api", "billing"]
