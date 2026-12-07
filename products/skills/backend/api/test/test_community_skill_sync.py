from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase

from parameterized import parameterized

from ...marketplace.packaging import SPEC_DESCRIPTION_MAX_LENGTH
from ...models.community_skills import CommunitySkill
from ..community_scout_config import validate_shareable_scout_config
from ..community_skill_sync import _validate_entry_shape, _validate_entry_within_caps, sync_community_skills_from_github
from ..skill_services import MAX_SKILL_BODY_BYTES


def _create_community_skill(
    *,
    slug: str = "web-analytics-triage",
    name: str = "Web analytics triage",
    trust_tier: str = "official",
    install_count: int = 0,
    deleted: bool = False,
) -> CommunitySkill:
    return CommunitySkill.objects.create(
        slug=slug,
        name=name,
        description="Investigate a change in web traffic.",
        body="# Triage\nDo the thing.",
        trust_tier=trust_tier,
        tags=["web-analytics"],
        install_count=install_count,
        deleted=deleted,
    )


class TestCommunitySkillSyncValidation(SimpleTestCase):
    def test_description_uses_spec_limit_instead_of_storage_limit(self) -> None:
        entry = {
            "slug": "boundary-skill",
            "name": "Boundary skill",
            "description": "x" * SPEC_DESCRIPTION_MAX_LENGTH,
            "body": "# Boundary",
        }

        _validate_entry_within_caps(entry)

        entry["description"] += "x"
        with self.assertRaisesRegex(ValueError, f"exceeds the {SPEC_DESCRIPTION_MAX_LENGTH} character limit"):
            _validate_entry_within_caps(entry)


class TestCommunitySkillScoutEntryValidation(SimpleTestCase):
    def _entry(self, **overrides) -> dict:
        return {
            "slug": "signals-scout-feed",
            "name": "Feed scout",
            "description": "Watch a feed for problems.",
            "body": "# Scout",
            **overrides,
        }

    def test_scout_entry_keeps_its_shareable_settings(self) -> None:
        _validate_entry_shape(
            self._entry(kind="scout", scout_config={"run_interval_minutes": 720, "emit": False, "tags": ["feeds"]})
        )

    def test_scout_tags_are_stored_in_the_slug_form_the_setup_flow_keeps(self) -> None:
        # The setup form normalizes a tag to a lowercase slug, so a catalog entry that stored the
        # raw spelling would arrive as a tag nobody can filter the fleet by.
        entry = self._entry(kind="scout", scout_config={"tags": ["Web Analytics", "web_analytics", "Revenue"]})
        _validate_entry_shape(entry)
        self.assertEqual(validate_shareable_scout_config(entry["scout_config"])["tags"], ["revenue", "web-analytics"])

    @parameterized.expand(
        [
            ("an unknown kind", {"kind": "agent"}, "is not one of"),
            ("a false kind", {"kind": False}, "is not one of"),
            ("a zero kind", {"kind": 0}, "is not one of"),
            ("settings on a plain skill", {"scout_config": {"emit": False}}, "only valid on a 'scout'"),
            # The three that grant a scout reach into a project — never carried by a published one.
            ("network access", {"kind": "scout", "scout_config": {"network_access": "full"}}, "cannot carry"),
            ("a pinned model", {"kind": "scout", "scout_config": {"model": "claude"}}, "cannot carry"),
            (
                "gateway servers",
                {"kind": "scout", "scout_config": {"mcp_gateway_server_ids": ["abc"]}},
                "cannot carry",
            ),
            (
                "a cadence under the floor",
                {"kind": "scout", "scout_config": {"run_interval_minutes": 5}},
                "must be between",
            ),
            (
                "an invalid cron",
                {"kind": "scout", "scout_config": {"run_cron_schedule": "61 9 * * *"}},
                "valid five-field",
            ),
            (
                "a cron under the cadence floor",
                {"kind": "scout", "scout_config": {"run_cron_schedule": "* * * * *"}},
                "at least 30 minutes",
            ),
            (
                "a cron that never occurs",
                {"kind": "scout", "scout_config": {"run_cron_schedule": "0 0 31 2 *"}},
                "real date",
            ),
            (
                # Signals refuses one outright, so accepting it here would sync a tag the setup form
                # silently drops rather than one the created scout carries.
                "a tag that normalizes to nothing",
                {"kind": "scout", "scout_config": {"tags": ["!!!"]}},
                "empty once normalized",
            ),
            (
                "bundled files",
                {"kind": "scout", "files": [{"path": "references/g.md", "content": "x"}]},
                "cannot bundle files",
            ),
        ]
    )
    def test_rejects(self, _name, overrides, message) -> None:
        with self.assertRaisesRegex(ValueError, message):
            _validate_entry_shape(self._entry(**overrides))


class TestCommunitySkillSync(APIBaseTest):
    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_upserts_and_soft_deletes_missing(self, mock_get) -> None:
        _create_community_skill(slug="stale-skill", install_count=3)

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "version": 1,
            "skills": [
                {
                    "slug": "fresh-skill",
                    "name": "Fresh skill",
                    "description": "New one",
                    "body": "# Fresh",
                    "trust_tier": "community",
                    "source_sha": "abc123",
                    "files": [{"path": "ref.md", "content": "x"}],
                }
            ],
        }

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 1})

        fresh = CommunitySkill.objects.get(slug="fresh-skill")
        self.assertEqual(fresh.files.count(), 1)
        self.assertFalse(fresh.deleted)
        self.assertIsNotNone(fresh.published_at)

        self.assertTrue(CommunitySkill.objects.get(slug="stale-skill").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_skips_unchanged_sha(self, mock_get) -> None:
        existing = _create_community_skill(slug="web-analytics-triage")
        CommunitySkill.objects.filter(pk=existing.pk).update(source_sha="same-sha")

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "web-analytics-triage",
                    "name": "Web analytics triage",
                    "description": "Investigate a change in web traffic.",
                    "source_sha": "same-sha",
                }
            ],
        }

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 0, "skipped": 1, "removed": 0})

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_reconciles_new_fields_for_an_unchanged_sha(self, mock_get) -> None:
        existing = _create_community_skill(slug="signals-scout-feed")
        CommunitySkill.objects.filter(pk=existing.pk).update(source_sha="same-sha", kind="skill", scout_config={})
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "signals-scout-feed",
                    "name": "Feed scout",
                    "description": "Watch the feed.",
                    "body": "# Scout",
                    "source_sha": "same-sha",
                    "kind": "scout",
                    "scout_config": {"run_interval_minutes": 720},
                    "publisher_key": "0123abcd0123abcd0123abcd0123abcd",
                }
            ]
        }

        result = sync_community_skills_from_github()

        existing.refresh_from_db()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 0})
        self.assertEqual(existing.kind, "scout")
        self.assertEqual(existing.scout_config, {"run_interval_minutes": 720})
        self.assertEqual(existing.publisher_key, "0123abcd0123abcd0123abcd0123abcd")

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_empty_registry_does_not_wipe_catalog(self, mock_get) -> None:
        _create_community_skill(slug="keep-me")

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {"skills": []}

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 0, "skipped": 0, "removed": 0})
        self.assertFalse(CommunitySkill.objects.get(slug="keep-me").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_skips_malformed_entry_but_still_reconciles(self, mock_get) -> None:
        _create_community_skill(slug="stale-skill")

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {"slug": "fresh-skill", "name": "Fresh skill", "description": "New one", "body": "# Fresh"},
                {"slug": "bad-skill"},  # missing required name/description
            ],
        }

        # One bad entry must not abort the loop or block the soft-delete of stale-skill.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 1, "removed": 1})
        self.assertTrue(CommunitySkill.objects.filter(slug="fresh-skill", deleted=False).exists())
        self.assertFalse(CommunitySkill.objects.filter(slug="bad-skill").exists())
        self.assertTrue(CommunitySkill.objects.get(slug="stale-skill").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_does_not_wipe_catalog_when_no_valid_slugs(self, mock_get) -> None:
        _create_community_skill(slug="keep-me")

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [{"name": "no slug here"}, {"foo": "bar"}],
        }

        # Non-empty registry that parses to zero valid slugs must not soft-delete everything.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 0, "skipped": 0, "removed": 0})
        self.assertFalse(CommunitySkill.objects.get(slug="keep-me").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_skips_oversized_entry(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "huge-skill",
                    "name": "Huge skill",
                    "description": "Too big",
                    "body": "x" * (MAX_SKILL_BODY_BYTES + 1),
                }
            ],
        }

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 0, "skipped": 1, "removed": 0})
        self.assertFalse(CommunitySkill.objects.filter(slug="huge-skill").exists())

    @parameterized.expand(
        [
            ("overlong_name", {"name": "n" * 65}),
            ("overlong_slug", {"slug": "s" * 65}),
            ("overlong_description", {"description": "d" * (SPEC_DESCRIPTION_MAX_LENGTH + 1)}),
            ("overlong_source_sha", {"source_sha": "s" * 65}),
            ("overlong_publisher_key", {"publisher_key": "a" * 65}),
            ("overlong_file_path", {"files": [{"path": "p" * 501, "content": "x"}]}),
            ("overlong_content_type", {"files": [{"path": "a.md", "content": "x", "content_type": "t" * 101}]}),
            (
                "duplicate_file_paths",
                {"files": [{"path": "ref.md", "content": "a"}, {"path": "ref.md", "content": "b"}]},
            ),
            ("non_string_body", {"body": {"nested": "object"}}),
            ("non_dict_file", {"files": ["not-a-dict"]}),
            # A non-string bounded field has a len(), so a length-only check would pass it and
            # CharField would persist its repr as the catalog's visible text.
            ("non_string_name", {"name": ["Bad", "skill"]}),
            ("non_string_source_sha", {"source_sha": {"sha": "abc"}}),
            # Falsy non-strings are the sharper case: an `or ""` fallback coerces them to "" for
            # the length check while the raw value is what reaches the column, so Char/TextField
            # persists "False" / "0" / "[]" as the catalog's visible text.
            ("false_name", {"name": False}),
            ("zero_description", {"description": 0}),
            ("empty_list_source_sha", {"source_sha": []}),
            ("non_string_content_type", {"files": [{"path": "a.md", "content": "x", "content_type": ["text/md"]}]}),
            ("falsy_non_string_content_type", {"files": [{"path": "a.md", "content": "x", "content_type": 0}]}),
            ("falsy_non_string_file_content", {"files": [{"path": "a.md", "content": False}]}),
            # A falsy non-list `files` normalized to [] would count as "no files" — the upsert
            # deletes the existing files first, so a live skill would lose its whole bundle.
            ("falsy_non_list_files", {"files": {}}),
            # Blank passes the type and length checks but leaves a nameless catalog card, and a
            # blank description is refused by compute_spec_problems.
            ("blank_name", {"name": "   "}),
            ("blank_description", {"description": ""}),
            # Case-only collisions break a case-insensitive filesystem, and the marketplace
            # tree-safety check drops the entire skill from the generated clone.
            (
                "case_only_duplicate_file_paths",
                {
                    "files": [
                        {"path": "references/Guide.md", "content": "a"},
                        {"path": "references/guide.md", "content": "b"},
                    ]
                },
            ),
            # `$` matches before a trailing newline, so a match-only check would let the newline
            # into the slug — the URL segment and the default installed-skill name.
            ("trailing_newline_slug", {"slug": "bad-skill\n"}),
            # Paths that would synthesize a corrupt git/export tree, rejected at ingest the same
            # way the skill create/import paths reject them.
            ("traversal_file_path", {"files": [{"path": "../secret", "content": "x"}]}),
            ("absolute_file_path", {"files": [{"path": "/etc/passwd", "content": "x"}]}),
            ("reserved_file_path", {"files": [{"path": "SKILL.md", "content": "x"}]}),
            (
                "backslash_duplicate_file_paths",
                {"files": [{"path": "ref/g.md", "content": "a"}, {"path": "ref\\g.md", "content": "b"}]},
            ),
            # Shape checks: a slug DRF can't route, or a mistyped metadata/tags/allowed_tools that
            # would 500 the list/detail render or fracture allowed-tools on export.
            ("non_routable_slug", {"slug": "triage.v2"}),
            # Installs under its slug, so a slug PostHog bundles would land a catalog skill under a
            # bundled name.
            ("bundled_skill_slug", {"slug": "signals-scout-logs"}),
            ("scalar_metadata", {"metadata": 5}),
            ("non_list_tags", {"tags": 5}),
            ("whitespace_allowed_tool", {"allowed_tools": ["Bash Write"]}),
        ]
    )
    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_isolates_constraint_violating_entry(self, _name, bad_fields, mock_get) -> None:
        _create_community_skill(slug="stale-skill")
        bad_entry = {"slug": "bad-skill", "name": "Bad skill", "description": "Bad", "body": "# Bad", **bad_fields}

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {"slug": "fresh-skill", "name": "Fresh skill", "description": "New one", "body": "# Fresh"},
                bad_entry,
            ],
        }

        # An entry that would overflow a column, hit the unique file-path constraint, or be the
        # wrong shape (AttributeError) must be skipped without aborting the loop or blocking
        # reconciliation of the healthy entries.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 1, "removed": 1})
        self.assertTrue(CommunitySkill.objects.filter(slug="fresh-skill", deleted=False).exists())
        self.assertFalse(CommunitySkill.objects.filter(slug=bad_entry["slug"]).exists())
        self.assertTrue(CommunitySkill.objects.get(slug="stale-skill").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_does_not_wipe_catalog_when_all_slugged_entries_invalid(self, mock_get) -> None:
        _create_community_skill(slug="keep-me")

        mock_get.return_value.raise_for_status.return_value = None
        # Entry carries a slug but is otherwise malformed — it must not satisfy the reconciliation
        # safeguard on its own, or the whole catalog gets soft-deleted until a later good sync.
        mock_get.return_value.json.return_value = {"skills": [{"slug": "broken"}]}

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 0, "skipped": 1, "removed": 0})
        self.assertFalse(CommunitySkill.objects.get(slug="keep-me").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_coerces_null_body_to_empty_string(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [{"slug": "nullish", "name": "Nullish", "description": "Null body", "body": None}],
        }

        # A present-but-null body would violate the non-nullable TextField; coerce it to "" instead.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 0})
        self.assertEqual(CommunitySkill.objects.get(slug="nullish").body, "")

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_coerces_null_collection_fields_to_empty(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "nullish",
                    "name": "Nullish",
                    "description": "Explicit nulls",
                    "body": "# Nullish",
                    "allowed_tools": None,
                    "metadata": None,
                    "tags": None,
                }
            ],
        }

        # An explicitly-null collection makes .get return None rather than the model default,
        # which these non-nullable JSON columns reject at insert time.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 0})
        skill = CommunitySkill.objects.get(slug="nullish")
        self.assertEqual((skill.allowed_tools, skill.metadata, skill.tags), ([], {}, []))

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_survives_unhashable_slug(self, mock_get) -> None:
        _create_community_skill(slug="stale-skill")

        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {"slug": {"nested": "object"}, "name": "Unhashable", "description": "d", "body": "# b"},
                {"slug": "fresh-skill", "name": "Fresh skill", "description": "New one", "body": "# Fresh"},
            ],
        }

        # A truthy-but-unhashable slug is tracked in a set outside the per-entry boundary, so it
        # would raise TypeError and abort the sync before later entries or reconciliation ran.
        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 1})
        self.assertTrue(CommunitySkill.objects.filter(slug="fresh-skill", deleted=False).exists())
        self.assertTrue(CommunitySkill.objects.get(slug="stale-skill").deleted)

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_lets_operational_database_errors_escape(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [{"slug": "fresh-skill", "name": "Fresh skill", "description": "New one", "body": "# Fresh"}],
        }

        # A connection loss / failover / statement timeout is not one bad entry. Swallowing it
        # would report a successful sync (and skip reconciliation) while the catalog went stale.
        with patch(
            "products.skills.backend.api.community_skill_sync._upsert_community_skill",
            side_effect=OperationalError("server closed the connection unexpectedly"),
        ):
            with self.assertRaises(OperationalError):
                sync_community_skills_from_github()

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_persists_kind_and_scout_config(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "signals-scout-feed",
                    "name": "Feed scout",
                    "description": "Watch a feed for problems.",
                    "body": "# Scout",
                    "kind": "scout",
                    "scout_config": {"run_interval_minutes": 720, "emit": False},
                },
                {
                    "slug": "plain-skill",
                    "name": "Plain skill",
                    "description": "Do a thing.",
                    "body": "# Plain",
                },
            ]
        }

        sync_community_skills_from_github()

        scout = CommunitySkill.objects.get(slug="signals-scout-feed")
        self.assertEqual(scout.kind, "scout")
        self.assertEqual(scout.scout_config, {"run_interval_minutes": 720, "emit": False})
        plain = CommunitySkill.objects.get(slug="plain-skill")
        self.assertEqual(plain.kind, "skill")
        self.assertEqual(plain.scout_config, {})

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_lowercases_tags(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "web-analytics-triage",
                    "name": "Web analytics triage",
                    "description": "Investigate a change in web traffic.",
                    "body": "# Triage",
                    "tags": ["Web-Analytics", "SQL"],
                }
            ],
        }

        # Tags are stored lowercased so the case-insensitive tag/search filters match reliably.
        sync_community_skills_from_github()
        self.assertEqual(CommunitySkill.objects.get(slug="web-analytics-triage").tags, ["web-analytics", "sql"])

    @patch("products.skills.backend.api.community_skill_sync.github_request")
    def test_sync_coerces_unknown_trust_tier_to_community(self, mock_get) -> None:
        mock_get.return_value.raise_for_status.return_value = None
        mock_get.return_value.json.return_value = {
            "skills": [
                {
                    "slug": "shady-skill",
                    "name": "Shady skill",
                    "description": "Claims a bogus tier",
                    "body": "# Shady",
                    "trust_tier": "definitely-official",
                }
            ],
        }

        result = sync_community_skills_from_github()
        self.assertEqual(result, {"synced": 1, "skipped": 0, "removed": 0})
        self.assertEqual(CommunitySkill.objects.get(slug="shady-skill").trust_tier, "community")
