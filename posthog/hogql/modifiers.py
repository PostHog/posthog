from typing import TYPE_CHECKING, Optional, overload

from posthog.cloud_utils import is_cloud
from posthog.run_mode import RunMode, run_mode
from posthog.schema_enums import (
    BounceRatePageViewMode,
    InCohortVia,
    InlineCohortCalculation,
    MaterializationMode,
    PersonsArgMaxVersion,
    PersonsOnEventsMode,
    PropertyGroupsMode,
    SessionsV2JoinMode,
    SessionTableVersion,
)

# This module loads at django.setup() via Team; posthog.schema (the pydantic models) is
# runtime-imported in the functions that build modifier objects to keep it off that path.
if TYPE_CHECKING:
    from posthog.schema import HogQLQueryModifiers

    from posthog.models import Team, User

# The teams that can still read the v1 sessions table, per production region. The v1 table holds rows only for the
# teams in ALLOWED_TEAM_IDS (posthog/models/sessions/sql.py), so for any other team v1 would return no sessions.
# For a team not listed here, a v1 modifier resolves to AUTO, and the team API refuses to save v1.
# Other run modes (self-hosted, local, CI) keep v1 for every team.
SESSIONS_V1_TEAM_IDS_BY_REGION: dict[RunMode, frozenset[int]] = {
    RunMode.CLOUD_US: frozenset({13610, 19279, 21173, 29929, 32050}),
    RunMode.CLOUD_EU: frozenset({9910, 11775}),
}


def can_use_sessions_v1(team_id: int | None) -> bool:
    team_ids = SESSIONS_V1_TEAM_IDS_BY_REGION.get(run_mode())
    return team_ids is None or team_id in team_ids


@overload
def alias_poe_mode_for_legacy(persons_on_events_mode: PersonsOnEventsMode) -> PersonsOnEventsMode: ...
@overload
def alias_poe_mode_for_legacy(persons_on_events_mode: PersonsOnEventsMode | None) -> PersonsOnEventsMode | None: ...
def alias_poe_mode_for_legacy(persons_on_events_mode: PersonsOnEventsMode | None) -> PersonsOnEventsMode | None:
    if persons_on_events_mode == PersonsOnEventsMode.PERSON_ID_OVERRIDE_PROPERTIES_JOINED:
        # PERSON_ID_OVERRIDE_PROPERTIES_JOINED is not implemented in legacy insights
        # It's functionally the same as DISABLED, just slower - hence aliasing to DISABLED
        return PersonsOnEventsMode.DISABLED
    return persons_on_events_mode


def create_default_modifiers_for_user(
    user: "User", team: "Team", modifiers: Optional["HogQLQueryModifiers"] = None
) -> "HogQLQueryModifiers":
    from posthog.schema import HogQLQueryModifiers  # noqa: PLC0415

    if modifiers is None:
        modifiers = HogQLQueryModifiers()
    else:
        modifiers = modifiers.model_copy()

    return create_default_modifiers_for_team(team, modifiers)


def create_default_modifiers_for_team(
    team: "Team", modifiers: Optional["HogQLQueryModifiers"] = None
) -> "HogQLQueryModifiers":
    from pydantic import ValidationError  # noqa: PLC0415

    from posthog.schema import CustomChannelRule, HogQLQueryModifiers  # noqa: PLC0415

    if modifiers is None:
        modifiers = HogQLQueryModifiers()
    else:
        modifiers = modifiers.model_copy()

    if modifiers.useMaterializedViews is None:
        modifiers.useMaterializedViews = True

    if isinstance(team.modifiers, dict):
        for key, value in team.modifiers.items():
            # A modifier removed from the schema can stay stored on a project, and the model rejects unknown fields.
            if key not in HogQLQueryModifiers.model_fields:
                continue
            # A project's early opt-in. It is applied after this loop, because a query's modifier, an enclosing
            # query and a staff switch outrank it.
            if key == "useNewEventsSchema":
                continue
            if getattr(modifiers, key, None) is None:
                if key == "customChannelTypeRules":
                    # don't break all queries if customChannelTypeRules are invalid
                    try:
                        if isinstance(value, list):
                            value = [CustomChannelRule(**rule) if isinstance(rule, dict) else rule for rule in value]
                            setattr(modifiers, key, value)
                    except ValidationError:
                        pass
                elif key == "customBotDefinitions":
                    # parse_rules drops the entries that don't parse — one bad entry should not
                    # take a project's whole bot list out of every query. warn_on_drop=False
                    # because this runs per query; the API list and save paths report drops.
                    from products.web_analytics.backend.hogql_queries.custom_bot_definitions import (  # noqa: PLC0415
                        parse_rules,
                    )

                    if isinstance(value, list):
                        setattr(modifiers, key, parse_rules(value, warn_on_drop=False))
                else:
                    setattr(modifiers, key, value)

    # Deferred: keeps posthog.models off this module's import path.
    from posthog.models.event.new_events_schema import (  # noqa: PLC0415
        events_table_override,
        project_opted_in_to_new_events_table,
    )

    if events_table_override(modifiers) is None and project_opted_in_to_new_events_table(team):
        modifiers.useNewEventsSchema = True

    if modifiers.optimizeProjections is None:
        modifiers.optimizeProjections = True

    if modifiers.materializeRepeatedCTEs is None and is_cloud():
        from posthog.ph_client import (
            feature_enabled_or_false,  # noqa: PLC0415 -- keeps the analytics client off django.setup's import path
        )

        if feature_enabled_or_false(
            "hogql-materialize-repeated-ctes",
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        ):
            modifiers.materializeRepeatedCTEs = True

    if modifiers.optimizeCrossJoins is None and is_cloud():
        from posthog.ph_client import (
            feature_enabled_or_false,  # noqa: PLC0415 -- keeps the analytics client off django.setup's import path
        )

        if feature_enabled_or_false(
            "hogql-optimize-cross-joins",
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        ):
            modifiers.optimizeCrossJoins = True

    from products.web_analytics.backend.hogql_queries.cookieless_flag import (  # noqa: PLC0415 - keeps posthog.schema off the django.setup() import path
        resolve_cookieless_traffic_is_regular_modifier,
    )

    modifiers.cookielessTrafficIsRegular = resolve_cookieless_traffic_is_regular_modifier(
        team, modifiers.cookielessTrafficIsRegular
    )

    set_default_modifier_values(modifiers, team)

    return modifiers


def set_default_modifier_values(modifiers: "HogQLQueryModifiers", team: "Team"):
    if modifiers.personsOnEventsMode is None:
        modifiers.personsOnEventsMode = team.person_on_events_mode_flag_based_default

    if modifiers.personsArgMaxVersion is None:
        modifiers.personsArgMaxVersion = PersonsArgMaxVersion.AUTO

    if modifiers.inCohortVia is None:
        modifiers.inCohortVia = InCohortVia.AUTO

    if modifiers.materializationMode is None or modifiers.materializationMode == MaterializationMode.AUTO:
        modifiers.materializationMode = MaterializationMode.LEGACY_NULL_AS_NULL

    if modifiers.optimizeJoinedFilters is None:
        modifiers.optimizeJoinedFilters = False

    # typeAwareCastSimplification deliberately gets no explicit default: None is falsy at the
    # printer gate, stays out of the serialized cache payload (an explicit False would change every
    # query's cache key on deploy for zero behavior change), and remains overridable per team via
    # team.modifiers. Flipping the default on is a deliberate follow-up that carries the emitted-SQL
    # snapshot churn for review.

    if modifiers.bounceRatePageViewMode is None:
        modifiers.bounceRatePageViewMode = BounceRatePageViewMode.COUNT_PAGEVIEWS

    if modifiers.sessionTableVersion is None or (
        modifiers.sessionTableVersion == SessionTableVersion.V1 and not can_use_sessions_v1(team.pk)
    ):
        modifiers.sessionTableVersion = SessionTableVersion.AUTO

    if modifiers.sessionsV2JoinMode is None:
        modifiers.sessionsV2JoinMode = SessionsV2JoinMode.UUID

    if modifiers.useMaterializedViews is None:
        modifiers.useMaterializedViews = True

    if modifiers.propertyGroupsMode is None and is_cloud():
        modifiers.propertyGroupsMode = PropertyGroupsMode.OPTIMIZED

    if modifiers.convertToProjectTimezone is None:
        modifiers.convertToProjectTimezone = True

    if modifiers.inlineCohortCalculation is None:
        modifiers.inlineCohortCalculation = InlineCohortCalculation.AUTO

    if modifiers.sessionIdPushdown is None:
        modifiers.sessionIdPushdown = False

    if modifiers.sessionPropertyPreAggregation is None:
        modifiers.sessionPropertyPreAggregation = False


def set_default_in_cohort_via(modifiers: "HogQLQueryModifiers") -> "HogQLQueryModifiers":
    if modifiers.inCohortVia is None or modifiers.inCohortVia == InCohortVia.AUTO:
        modifiers.inCohortVia = InCohortVia.SUBQUERY

    return modifiers
