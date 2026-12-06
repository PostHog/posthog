from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Optional, overload

from django.conf import settings

from posthog.cloud_utils import is_cloud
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


SESSIONS_V3_NEW_ORGS_FLAG = "sessions-v3-new-orgs"
SESSIONS_V3_ROLLOUT_FLAG = "sessions-v3-rollout"
SESSIONS_V3_SQL_API_WAREHOUSE_FLAG = "sessions-v3-sql-api-warehouse"

# A session can start up to a day before its events, so a read that starts within a day of the coverage start may
# need a session that v3 does not hold.
SESSIONS_V3_COVERAGE_MARGIN = timedelta(days=1)

# A fixed date, not a rolling window, so that an organization never moves back to v2 as it ages.
SESSIONS_V3_NEW_ORGS_CUTOFF = datetime(2026, 11, 3, tzinfo=UTC)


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
    team: "Team",
    modifiers: Optional["HogQLQueryModifiers"] = None,
    *,
    sessions_reads_from: datetime | None = None,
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
            # A query's "auto" asks for the default, and a version the project stores is its default.
            if getattr(modifiers, key, None) is None or (
                key == "sessionTableVersion" and modifiers.sessionTableVersion == SessionTableVersion.AUTO
            ):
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

    set_default_modifier_values(modifiers, team, sessions_reads_from=sessions_reads_from)

    return modifiers


def set_default_modifier_values(
    modifiers: "HogQLQueryModifiers", team: "Team", *, sessions_reads_from: datetime | None = None
) -> None:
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

    modifiers.sessionTableVersion = resolve_session_table_version(
        modifiers.sessionTableVersion, team, reads_from=sessions_reads_from
    )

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


def resolve_session_table_version(
    version: SessionTableVersion | None, team: "Team", *, reads_from: datetime | None = None
) -> SessionTableVersion:
    """The sessions table a query reads when it leaves the version to the default.

    ``reads_from`` is the earliest time the query reads, or None when the caller does not know it, as for HogQL SQL
    and warehouse builds.
    """
    if version not in (None, SessionTableVersion.AUTO):
        return version
    coverage_start = _sessions_v3_coverage_start()
    if coverage_start is None:
        return SessionTableVersion.AUTO
    if _sessions_v3_is_project_default(team, coverage_start):
        return SessionTableVersion.V3
    if reads_from is None or not _organization_flag_enabled(SESSIONS_V3_ROLLOUT_FLAG, team):
        return SessionTableVersion.AUTO
    # raw_sessions_v3 is complete only from the coverage start. A project created before it can have older
    # sessions, so it reads v3 only when the query provably starts inside the coverage.
    if team.created_at < coverage_start and reads_from < coverage_start + SESSIONS_V3_COVERAGE_MARGIN:
        return SessionTableVersion.AUTO
    return SessionTableVersion.V3


def sessions_v3_needs_read_start(team: "Team") -> bool:
    """Whether the read start can decide the version: resolve_session_table_version reads v3 for this team only
    when it gets one."""
    coverage_start = _sessions_v3_coverage_start()
    return (
        coverage_start is not None
        and not _sessions_v3_is_project_default(team, coverage_start)
        and _organization_flag_enabled(SESSIONS_V3_ROLLOUT_FLAG, team)
    )


def sessions_v3_is_team_default(team: "Team") -> bool:
    stored = team.modifiers.get("sessionTableVersion") if isinstance(team.modifiers, dict) else None
    coverage_start = _sessions_v3_coverage_start()
    return (
        stored in (None, SessionTableVersion.AUTO.value)
        and coverage_start is not None
        and (
            _sessions_v3_is_project_default(team, coverage_start)
            or _organization_flag_enabled(SESSIONS_V3_ROLLOUT_FLAG, team)
        )
    )


def _sessions_v3_is_project_default(team: "Team", coverage_start: datetime) -> bool:
    # v3 is the default for every read, whatever its range, only for a project created on or after the coverage
    # start, because such a project has no sessions older than the coverage. Imported history with older timestamps
    # is the exception: raw_sessions_v3 holds it only when it was ingested after the v3 pipeline started. The
    # new-organizations flag uses the organization's creation date, so that every project of an organization reads
    # the same table.
    if team.created_at < coverage_start:
        return False
    if team.organization.created_at >= max(coverage_start, SESSIONS_V3_NEW_ORGS_CUTOFF) and _organization_flag_enabled(
        SESSIONS_V3_NEW_ORGS_FLAG, team
    ):
        return True
    return _project_flag_enabled(SESSIONS_V3_SQL_API_WAREHOUSE_FLAG, team)


def _sessions_v3_coverage_start() -> datetime | None:
    if not is_cloud():
        return None

    from posthog.hogql.database.schema.sessions_v3 import (  # noqa: PLC0415 -- the schema module imports this one
        SESSIONS_V3_COVERAGE_START_BY_REGION,
    )

    return SESSIONS_V3_COVERAGE_START_BY_REGION.get((settings.CLOUD_DEPLOYMENT or "").upper())


def _organization_flag_enabled(flag: str, team: "Team") -> bool:
    from posthog.ph_client import (
        feature_enabled_or_false,  # noqa: PLC0415 -- keeps the analytics client off django.setup's import path
    )

    return feature_enabled_or_false(
        flag,
        str(team.uuid),
        groups={"organization": str(team.organization_id), "project": str(team.id)},
        group_properties={
            "organization": {"id": str(team.organization_id)},
            "project": {"id": str(team.id)},
        },
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


def _project_flag_enabled(flag: str, team: "Team") -> bool:
    from posthog.ph_client import (
        feature_enabled_or_false,  # noqa: PLC0415 -- keeps the analytics client off django.setup's import path
    )

    return feature_enabled_or_false(
        flag,
        str(team.uuid),
        groups={"project": str(team.id)},
        group_properties={"project": {"id": str(team.id)}},
        only_evaluate_locally=True,
        send_feature_flag_events=False,
    )


def set_default_in_cohort_via(modifiers: "HogQLQueryModifiers") -> "HogQLQueryModifiers":
    if modifiers.inCohortVia is None or modifiers.inCohortVia == InCohortVia.AUTO:
        modifiers.inCohortVia = InCohortVia.SUBQUERY

    return modifiers
