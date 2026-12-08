import logging

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from posthog.models.team.extensions import register_team_extension_signal

from products.feature_flags.backend.facade.enums import FlagEvaluationsMode

logger = logging.getLogger(__name__)

# Ceiling on a staff-granted max_feature_flags_override. The global default exists to bound the
# flag-definitions blob and the flags service's in-memory flag set, so an unbounded grant would
# reintroduce the memory risk the limit was added for. This assumes MAX_FEATURE_FLAGS_PER_TEAM
# stays below it: raising that env var past this value would leave staff able only to lower a
# team's limit. A constant rather than a setting because it feeds the mutation serializer's
# max_value, which drf-spectacular bakes into api.zod.ts as a literal, and the CHECK constraint
# below, which a migration has to name at a fixed value.
# Lives here rather than in flag_limits.py so the model can bound its own field: flag_limits
# imports this module, so the constant has to sit on the lower side of that edge.
MAX_FEATURE_FLAGS_OVERRIDE_CEILING = 20_000

# Ceiling on a staff-granted max_archived_feature_flags_override, for the same reasons. Archived flags
# are disabled, so the flags service leaves them out of its payload, but loading them still costs
# memory when the flag caches are built. This assumes MAX_ARCHIVED_FEATURE_FLAGS_PER_TEAM stays below it.
MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING = 20_000


class PropertyMatchingVersion(models.IntegerChoices):
    LEGACY = 1, "Legacy"
    EXPLICIT = 2, "Explicit"


# Settings that the flags service and local-evaluation SDKs read from the team metadata and flag
# definitions caches, mapped to the value each takes for a team with no config row. A cache blob
# written before a setting existed also reads as this value.
CACHED_SETTING_DEFAULTS: dict[str, bool | int] = {
    "minimal_flag_called_events": False,
    "property_matching_version": PropertyMatchingVersion.LEGACY,
    "null_counts_as_not_set": False,
}


class TeamFeatureFlagsConfig(models.Model):
    """Internal-only team-level feature flags settings, written by staff and never by customers.

    Never expose this model through a customer-facing serializer, API endpoint, or settings UI.
    It holds server-controlled behavior rollouts and staff-granted limit overrides, not
    customer-editable preferences. The staff-only feature-flags-staff API
    (products/feature_flags/backend/api/staff_team_config.py, gated by IsStaffUser) is the only
    interactive write surface: it changes SDK-facing behavior one team at a time after staff
    verify compatible SDK versions, and it grants per-team flag-count overrides.
    Sanctioned writers: the team-creation signal below, get_or_create_team_extension, the
    staff-only feature-flags-staff API (gated by IsStaffUser), and management commands.
    """

    # db_constraint=False: a real FK constraint would take a SHARE ROW EXCLUSIVE
    # lock on posthog_team (a hot table) while migrating.
    team = models.OneToOneField("posthog.Team", on_delete=models.CASCADE, primary_key=True, db_constraint=False)

    # Allows SDKs to send slim $feature_flag_called events for flags without a
    # linked experiment. False = full events (legacy behavior). Stays False for
    # all teams, new or existing, until SDKs support the slim event shape; flip
    # per-team via the feature-flags-staff API once verified, or in bulk via a
    # management command.
    minimal_flag_called_events = models.BooleanField(default=False)

    # Version 1 preserves released SDK behavior. Version 2 uses explicit scalar and array
    # equality semantics. The database default protects older writers during rolling deploys.
    property_matching_version = models.SmallIntegerField(
        choices=PropertyMatchingVersion,
        default=PropertyMatchingVersion.LEGACY,
        db_default=PropertyMatchingVersion.LEGACY,
    )

    # When True, a property whose value is JSON null counts as not set for is_set and is_not_set.
    # HogQL treats a null value the same way. False keeps the flags service's behavior for teams
    # that already depend on a null value counting as set. Staff set it per team through the staff
    # team config endpoint.
    null_counts_as_not_set = models.BooleanField(default=False, db_default=False)

    # Raises or lowers this team's flag-count cap. Null means no override, falling back to the
    # global settings.MAX_FEATURE_FLAGS_PER_TEAM. Resolved by
    # products/feature_flags/backend/flag_limits.py, and read only when a write adds a flag to the
    # set the limit counts.
    # The validators only fire under full_clean() (a Django admin ModelForm), which no writer
    # uses today; the CHECK constraint below is what actually holds the bounds on every path,
    # including a management command that writes the field directly.
    max_feature_flags_override = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_FEATURE_FLAGS_OVERRIDE_CEILING)],
    )

    # Raises or lowers this team's archived-flag cap. Null means no override, falling back to the
    # global settings.MAX_ARCHIVED_FEATURE_FLAGS_PER_TEAM. Resolved by flag_limits.py, and read only
    # when a write adds a flag to the archived set. The CHECK constraint below holds the bounds.
    max_archived_feature_flags_override = models.PositiveIntegerField(
        null=True,
        blank=True,
        default=None,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING)],
    )

    # Nothing reads or writes this column. OrganizationFeatureFlagsConfig.flag_evaluations_mode holds
    # the mode. The database default keeps older writers, and raw INSERTs that omit this column, valid
    # during rolling deploys.
    flag_evaluations_mode = models.SmallIntegerField(
        choices=FlagEvaluationsMode.choices,
        default=FlagEvaluationsMode.EVENTS.value,
        db_default=FlagEvaluationsMode.EVENTS.value,
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                name="max_feature_flags_override_in_range",
                condition=models.Q(max_feature_flags_override__isnull=True)
                | models.Q(
                    max_feature_flags_override__gte=1,
                    max_feature_flags_override__lte=MAX_FEATURE_FLAGS_OVERRIDE_CEILING,
                ),
            ),
            models.CheckConstraint(
                name="max_archived_feature_flags_override_in_range",
                condition=models.Q(max_archived_feature_flags_override__isnull=True)
                | models.Q(
                    max_archived_feature_flags_override__gte=1,
                    max_archived_feature_flags_override__lte=MAX_ARCHIVED_FEATURE_FLAGS_OVERRIDE_CEILING,
                ),
            ),
        ]


register_team_extension_signal(TeamFeatureFlagsConfig, logger=logger)
