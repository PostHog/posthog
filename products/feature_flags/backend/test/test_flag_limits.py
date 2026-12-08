from posthog.test.base import BaseTest

from parameterized import parameterized

from posthog.models.team import Team
from posthog.models.team.extensions import get_or_create_team_extension

from products.feature_flags.backend.flag_limits import (
    get_max_archived_feature_flags_for_team,
    get_max_feature_flags_for_team,
)
from products.feature_flags.backend.models.team_feature_flags_config import TeamFeatureFlagsConfig

LIMITS = [
    ("flags", "max_feature_flags_override", "MAX_FEATURE_FLAGS_PER_TEAM", get_max_feature_flags_for_team),
    (
        "archived_flags",
        "max_archived_feature_flags_override",
        "MAX_ARCHIVED_FEATURE_FLAGS_PER_TEAM",
        get_max_archived_feature_flags_for_team,
    ),
]


class TestGetMaxFeatureFlagsForTeam(BaseTest):
    @parameterized.expand(
        [
            (f"{limit_name}_{case_name}", field, setting, getter, override, has_row, expected_limit)
            for limit_name, field, setting, getter in LIMITS
            for case_name, override, has_row, expected_limit in [
                # 777 rather than a production default, so a resolver that returned the
                # literal instead of reading the setting would fail these two rows.
                ("no_config_row", None, False, 777),
                ("null_override", None, True, 777),
                ("small_override_below_global", 1, True, 1),
                ("override_above_global", 5000, True, 5000),
            ]
        ]
    )
    def test_resolves_effective_limit(self, _name, field, setting, getter, override, has_row, expected_limit):
        if has_row:
            config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
            setattr(config, field, override)
            config.save(update_fields=[field])
        else:
            # Models a legacy team that predates this field, or any lookup that hasn't
            # lazily created the row yet: the resolver must fall back to the global default
            # rather than raising on the missing row.
            TeamFeatureFlagsConfig.objects.filter(team=self.team).delete()

        with self.settings(**{setting: 777}):
            self.assertEqual(getter(self.team.id), expected_limit)

    @parameterized.expand(LIMITS)
    def test_environment_team_resolves_the_override_from_its_project_root(self, _name, field, setting, getter):
        # Flags are project-scoped, so an environment team is charged its project's whole flag
        # count. Reading the override off the environment team instead of the root would leave a
        # granted team on the global default for every write routed through that environment.
        root_config = get_or_create_team_extension(self.team, TeamFeatureFlagsConfig)
        setattr(root_config, field, 5000)
        root_config.save(update_fields=[field])
        environment = Team.objects.create(
            organization=self.organization, project=self.project, parent_team=self.team, name="Environment"
        )

        with self.settings(**{setting: 777}):
            self.assertEqual(getter(environment.id), 5000)
