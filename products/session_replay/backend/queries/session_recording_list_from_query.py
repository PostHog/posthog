import json
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal, Optional, Union, cast

from django.conf import settings

import structlog
from dateutil.relativedelta import relativedelta
from opentelemetry import trace
from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.schema import (
    EventMatchScope,
    HogQLQueryModifiers,
    PropertyOperator,
    RecordingOrder,
    RecordingPropertyFilter,
    RecordingsQuery,
    SessionTableVersion,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.database.schema.sessions_v2 import LAZY_SESSIONS_FIELDS as SESSIONS_V2_FIELDS
from posthog.hogql.database.schema.sessions_v3 import (
    LAZY_SESSIONS_FIELDS as SESSIONS_V3_FIELDS,
    SESSIONS_V3_COVERAGE_START_BY_REGION,
)
from posthog.hogql.modifiers import create_default_modifiers_for_team
from posthog.hogql.parser import parse_select
from posthog.hogql.property import property_to_expr
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.clickhouse.query_tagging import tags_context
from posthog.cloud_utils import is_cloud
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.paginators import HogQLCursorPaginator, HogQLHasMorePaginator
from posthog.models import Team, User
from posthog.ph_client import feature_enabled_or_false
from posthog.types import AnyPropertyFilter

from products.access_control.backend.facade.user_access_control import UserAccessControlError
from products.session_replay.backend.facade.contracts import (
    GROUP_KEY_RESOLUTION_MAX_SECONDS,
    SessionRecordingQueryResult,
)
from products.session_replay.backend.models.metadata import ONGOING_SESSION_WINDOW_MINUTES
from products.session_replay.backend.queries.session_replay_events import uuidv7_session_lower_bound
from products.session_replay.backend.queries.sub_queries.base_query import SessionRecordingsListingBaseQuery
from products.session_replay.backend.queries.sub_queries.cohort_subquery import CohortPropertyGroupsSubQuery
from products.session_replay.backend.queries.sub_queries.events_subquery import (
    ReplayFiltersEventsSubQuery,
    SessionIdMatchPlan,
)
from products.session_replay.backend.queries.sub_queries.group_key_resolver import GroupKeyLookupBudget
from products.session_replay.backend.queries.sub_queries.person_ids_subquery import PersonsIdCompareOperation
from products.session_replay.backend.queries.sub_queries.person_props_subquery import PersonsPropertiesSubQuery
from products.session_replay.backend.queries.utils import (
    UnexpectedQueryProperties,
    _strip_person_and_event_and_cohort_properties,
    expand_test_account_filters,
    is_person_property_check_enabled,
    is_session_property,
    test_account_scoped_query,
)

if TYPE_CHECKING:
    from products.experiments.backend.facade.contracts import ExperimentExposureLinkage

logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


# Rolls the switch to sessions v3 out per team, and turns it off without a deploy.
REPLAY_SESSIONS_V3_FLAG = "replay-sessions-v3-recent"

# A "last 30 days" range starts at midnight in the team's timezone, up to a day before now minus 30 days.
REPLAY_SESSIONS_V3_MAX_RANGE = timedelta(days=31)

_SESSIONS_V2_ONLY_FIELDS = frozenset(SESSIONS_V2_FIELDS) - frozenset(SESSIONS_V3_FIELDS)


def _sessions_v3_coverage_start() -> datetime | None:
    if not is_cloud():
        return None
    return SESSIONS_V3_COVERAGE_START_BY_REGION.get((settings.CLOUD_DEPLOYMENT or "").upper())


class SessionRecordingListFromQuery(SessionRecordingsListingBaseQuery):
    SESSION_RECORDINGS_DEFAULT_LIMIT = 50

    _team: Team
    _query: RecordingsQuery

    BASE_QUERY: str = """
        SELECT s.session_id,
            any(s.team_id),
            any(s.distinct_id),
            min(s.min_first_timestamp) as start_time,
            max(s.max_last_timestamp) as end_time,
            dateDiff('SECOND', start_time, end_time) as duration,
            argMinMerge(s.first_url) as first_url,
            sum(s.click_count) as click_count,
            sum(s.keypress_count) as keypress_count,
            sum(s.mouse_activity_count) as mouse_activity_count,
            sum(s.active_milliseconds)/1000 as active_seconds,
            -- Concurrent tabs give overlapping blocks whose active time sums past the elapsed
            -- span, and only the per-block totals are stored, so the overlap cannot be removed.
            greatest(duration - active_seconds, 0) as inactive_seconds,
            sum(s.console_log_count) as console_log_count,
            sum(s.console_warn_count) as console_warn_count,
            sum(s.console_error_count) as console_error_count,
            max(s.retention_period_days) as retention_period_days,
            dateTrunc('DAY', start_time) + toIntervalDay(coalesce(retention_period_days, 30)) as expiry_time,
            date_diff('DAY', {python_now}, expiry_time) as recording_ttl,
            {ongoing_selection},
            -- Clamped to the 0-100 the schema documents. The expression adds seconds to event
            -- counts on both sides, so it is not a bounded ratio, and a session with no mouse
            -- activity and no duration divides zero by zero, which reaches here as NaN.
            round(least(greatest((
            ((sum(s.active_milliseconds) / 1000 + sum(s.click_count) + sum(s.keypress_count) + sum(s.console_error_count))) -- intent
            /
            ((sum(s.mouse_activity_count) + dateDiff('SECOND', start_time, end_time) + sum(s.console_error_count) + sum(s.console_log_count) + sum(s.console_warn_count)))
            * 100
            ), 0), 100), 2) as activity_score
        FROM raw_session_replay_events s
        WHERE {where_predicates}
        GROUP BY session_id
        HAVING {having_predicates}
        """

    @staticmethod
    def _get_result_columns() -> list[str]:
        """Returns the column order of the query results"""
        return [
            "session_id",
            "team_id",
            "distinct_id",
            "start_time",
            "end_time",
            "duration",
            "first_url",
            "click_count",
            "keypress_count",
            "mouse_activity_count",
            "active_seconds",
            "inactive_seconds",
            "console_log_count",
            "console_warn_count",
            "console_error_count",
            "retention_period_days",
            "expiry_time",
            "recording_ttl",
            "ongoing",
            "activity_score",
        ]

    @staticmethod
    def _data_to_return(results: list[Any] | None) -> list[dict[str, Any]]:
        default_columns = SessionRecordingListFromQuery._get_result_columns()

        return [
            {
                **dict(zip(default_columns, row[: len(default_columns)])),
            }
            for row in results or []
        ]

    def __init__(
        self,
        team: Team,
        query: RecordingsQuery,
        hogql_query_modifiers: HogQLQueryModifiers | None = None,
        allow_event_property_expansion: bool = False,
        max_execution_time: int | None = None,
        extra_having_predicates: list[ast.Expr] | None = None,
        session_ids_to_exclude: list[str] | None = None,
        # For callers that evaluate negative filters themselves against the fetched rows.
        skip_negative_blocklists: bool = False,
        bypass_date_window_for_session_ids: bool = False,
        user: User | None = None,
        events_sample_factor: float | None = None,
        events_timestamp_floor: datetime | None = None,
        # Opt-in: resolve group property filters to group keys instead of joining the groups table.
        # Naming the ClickHouse user is the opt-in, since the resolution is itself a heavy query.
        resolve_group_properties: ClickHouseUser | None = None,
        # Opt-in for the flagged combined event scan. Only the recordings list opts in, so deletes and
        # background scans keep the separate queries while the flag is tested.
        allow_combined_event_filters: bool = False,
        # Opt-in for callers whose extra_having_predicates read the exposed person's attributed
        # variant (as `any(exposure.variant)`): the experiment-exposure join then projects it.
        # The population is unchanged, so plain listings never need this.
        project_exposure_variant: bool = False,
        # For callers that read a short page as "no more matches", so a timeout must raise, not truncate.
        throw_on_timeout: bool = False,
        # AND'd onto the query whatever its operand, as the test-account filters are.
        required_properties: list[AnyPropertyFilter] | None = None,
        group_key_resolution_seconds: int = GROUP_KEY_RESOLUTION_MAX_SECONDS,
        # For callers that print the query rather than run it and need the same SQL on every build,
        # such as the rendered skill examples. Every "now"-relative bound then uses this instant.
        now: datetime | None = None,
        **_,
    ) -> None:
        if query.scope is not None:
            # Only RecordingsQueryRunner resolves a scope; listing it here would return every recording instead.
            raise ValidationError({"scope": "This endpoint can't list a scoped query. Use the query API instead."})
        self._now = now
        self._user = user
        self._throw_on_timeout = throw_on_timeout
        self._project_exposure_variant = project_exposure_variant
        # Storage-level SAMPLE on any events subqueries; opt-in for estimates.
        self._events_sample_factor = events_sample_factor
        # Extra lower bound on positive events subqueries, for callers that re-run often over a wide
        # session window and do not need each run to re-scan the whole range.
        self._events_timestamp_floor = events_timestamp_floor
        self._resolve_group_properties = resolve_group_properties
        # One budget for every builder this listing makes, so its group filters share one lookup allowance.
        self._group_key_budget = GroupKeyLookupBudget(group_key_resolution_seconds)
        self.events_subqueries_sampled = False
        self._allow_combined_event_filters = allow_combined_event_filters
        self._event_match_plan: SessionIdMatchPlan | None = None
        self._bypass_date_window_for_session_ids = bypass_date_window_for_session_ids
        # TRICKY: we need to make sure we init test account filters only once,
        # otherwise we'll end up with a lot of duplicated test account filters in the query
        expanded_query = query.model_copy(deep=True)
        # Test account filters are kept separate so they are always AND'd,
        # even when the user's filter operand is OR/ANY.
        self._test_account_filters: list[AnyPropertyFilter] = []
        if expanded_query.filter_test_accounts:
            self._test_account_filters = expand_test_account_filters(team)
        self._required_properties = [*(query.required_properties or []), *(required_properties or [])]
        self._test_account_filters = [*self._test_account_filters, *self._required_properties]

        # Route recording-type and $lib event filters from the user's property group to HAVING.
        # Recording metrics (duration, click_count, etc.) are aggregated columns that only exist
        # after GROUP BY. These come from the user's filter group, so they follow the match-any/all
        # operand — unlike predicates already in `having_predicates` (duration control, caller
        # eligibility baselines), which are always AND'd.
        self._operand_having_predicates: list[AnyPropertyFilter] = []
        if expanded_query.properties:
            remaining_properties = []
            for prop in expanded_query.properties:
                if getattr(prop, "type", None) == "event" and getattr(prop, "key", None) == "$lib":
                    recording_filter = RecordingPropertyFilter(
                        type="recording",
                        key="snapshot_library",
                        value=getattr(prop, "value", None),
                        operator=getattr(prop, "operator", PropertyOperator.EXACT),
                    )
                    self._operand_having_predicates.append(recording_filter)
                elif getattr(prop, "type", None) == "recording":
                    self._operand_having_predicates.append(prop)
                else:
                    remaining_properties.append(prop)
            expanded_query.properties = remaining_properties if remaining_properties else None

        super().__init__(team, expanded_query)

        # Use offset-based pagination only when offset is explicitly provided, otherwise use cursor-based
        # This provides backward compatibility while making cursor-based the default
        if expanded_query.offset is not None:
            # Backward compatibility: use offset-based pagination when offset is explicitly provided
            self._paginator: Union[HogQLCursorPaginator, HogQLHasMorePaginator] = HogQLHasMorePaginator(
                limit=expanded_query.limit or self.SESSION_RECORDINGS_DEFAULT_LIMIT, offset=expanded_query.offset
            )
        else:
            # Default: use cursor-based pagination (even on first page without 'after')
            order_field = expanded_query.order.value if expanded_query.order else RecordingOrder.START_TIME
            order_direction = expanded_query.order_direction or "DESC"

            # Create field index mapping for cursor extraction from tuple results
            field_indices = {field: idx for idx, field in enumerate(self._get_result_columns())}

            self._paginator = HogQLCursorPaginator(
                limit=expanded_query.limit or self.SESSION_RECORDINGS_DEFAULT_LIMIT,
                after=expanded_query.after,
                order_field=order_field,
                order_direction=order_direction,
                secondary_sort_field="session_id",
                field_indices=field_indices,
                use_having_clause=True,  # Session recordings query uses GROUP BY, so cursor conditions must be in HAVING
            )
        self._hogql_query_modifiers = hogql_query_modifiers
        self._allow_event_property_expansion = allow_event_property_expansion
        self._max_execution_time = max_execution_time
        self._extra_having_predicates = extra_having_predicates or []
        self._session_ids_to_exclude = session_ids_to_exclude
        self._skip_negative_blocklists = skip_negative_blocklists
        self._experiment_exposure_linkage: Optional[ExperimentExposureLinkage] = None

    def _current_time(self) -> datetime:
        return self._now or datetime.now(UTC)

    @cached_property
    def _execution_modifiers(self) -> HogQLQueryModifiers | None:
        # sessions v3 holds complete data only from its coverage start, so a team on the default table version
        # reads it only for recent ranges inside that coverage. An explicit version, requested or stored, wins.
        requested = self._hogql_query_modifiers
        if requested is not None and requested.sessionTableVersion not in (None, SessionTableVersion.AUTO):
            return requested
        stored = self._team.modifiers.get("sessionTableVersion") if isinstance(self._team.modifiers, dict) else None
        if stored not in (None, SessionTableVersion.AUTO.value) or self._references_sessions_v2_only_field():
            return requested
        coverage_start = _sessions_v3_coverage_start()
        if coverage_start is None or not self._sessions_v3_flag_enabled():
            return requested
        earliest = max(coverage_start, self._current_time() - REPLAY_SESSIONS_V3_MAX_RANGE)
        if self._bypass_date_window():
            # Pinned session ids skip the date window, so their own start times decide.
            if not self._pinned_sessions_start_after(earliest):
                return requested
        else:
            date_from = self.query_date_range.date_from()
            if date_from is None or date_from < earliest:
                return requested
        return (requested or HogQLQueryModifiers()).model_copy(update={"sessionTableVersion": SessionTableVersion.V3})

    def _resolved_sessions_table_version(self) -> SessionTableVersion:
        # The table the query reads, so the query_log tag compares v2 and v3 reads. It mirrors the HogQL database:
        # auto reads v2, and any other stored value, an unrecognized one included, keeps the v1 table. A stored
        # version arrives as a plain string that no one validated, so it is compared, never parsed.
        version = create_default_modifiers_for_team(self._team, self._execution_modifiers).sessionTableVersion
        if version in (None, SessionTableVersion.AUTO, SessionTableVersion.V2):
            return SessionTableVersion.V2
        if version == SessionTableVersion.V3:
            return SessionTableVersion.V3
        return SessionTableVersion.V1

    def _sessions_v3_flag_enabled(self) -> bool:
        team = self._team
        return feature_enabled_or_false(
            REPLAY_SESSIONS_V3_FLAG,
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id)},
            },
            only_evaluate_locally=True,
            send_feature_flag_events=False,
        )

    def _pinned_sessions_start_after(self, earliest: datetime) -> bool:
        # A UUIDv7 session id embeds its start time. An id without a usable one may be older, so it keeps v2.
        for session_id in self._query.session_ids or []:
            start = uuidv7_session_lower_bound(str(session_id))
            if start is None or start < earliest:
                return False
        return True

    def _references_sessions_v2_only_field(self) -> bool:
        # A filter on a field that only the v2 sessions table has would fail to resolve on v3. A bare name match
        # also covers HogQL expressions such as `session.$vitals_lcp > 2500`. Matching an event property of the
        # same name only keeps v2.
        filters = json.dumps(
            [self._query.model_dump(mode="json", exclude={"session_ids"}), self._test_account_filters], default=str
        )
        return any(name in filters for name in _SESSIONS_V2_ONLY_FIELDS)

    @tracer.start_as_current_span("SessionRecordingListFromQuery.run")
    def run(self) -> SessionRecordingQueryResult:
        # An explicitly empty id set matches nothing, but ClickHouse only finds that out after it
        # has built every subquery and GLOBAL JOIN side the filters ask for, and on precomputing
        # teams the exposure resolution below would first run its synchronous inserts. Neither can
        # change an empty result, so answer here and run nothing. The access check still runs: a
        # viewer the experiment denies gets the same refusal whatever the id set, so the empty
        # answer never tells them the filter was accepted.
        if isinstance(self._query.session_ids, list) and not self._query.session_ids:
            self._check_experiment_exposure_access()
            return SessionRecordingQueryResult(results=[], has_more_recording=False)

        # Resolved before query construction: the resolution validates the experiment and can
        # run preaggregation-job bookkeeping and synchronous ClickHouse inserts, which is run
        # work, not AST building.
        self._resolve_experiment_exposure()
        query = self.get_query()

        settings_args: dict[str, int | str] = {}
        if self._max_execution_time is not None:
            settings_args["max_execution_time"] = self._max_execution_time
        linkage = self._experiment_exposure_linkage
        if linkage is not None and linkage.live_scan_max_memory_bytes is not None:
            # Deliberately no exposure-specific rendering of the resulting memory kill: the
            # ceiling bounds the whole listing query (event filters, blocklist, aggregation),
            # not just the exposure scan, so only the platform's standard memory-limit error,
            # with its status, machine code, and narrow-your-filters guidance, is honest for
            # every cause.
            settings_args["max_memory_usage"] = linkage.live_scan_max_memory_bytes
        in_session_narrowed = linkage is not None and linkage.in_session
        if in_session_narrowed or self._throw_on_timeout:
            # Under a "break" timeout profile a timed-out query returns partial rows, which an in-session
            # listing or a `throw_on_timeout` caller would take as complete. So the execution-time kill throws.
            settings_args["timeout_overflow_mode"] = "throw"

        with tracer.start_as_current_span("SessionRecordingListFromQuery.paginate"):
            # Tagged around the listing execution only, so the tag marks exactly the queries that
            # carry the evidence scan and its GLOBAL IN set: the precompute builds that run during
            # linkage resolution and the blocklist probe below stay untagged.
            listing_tags: dict[str, Any] = {}
            if in_session_narrowed:
                listing_tags["experiment_exposures_in_session"] = True
            if self._query.event_match_scope == EventMatchScope.RECORDING:
                listing_tags["replay_event_match_scope"] = EventMatchScope.RECORDING.value
            listing_tags["replay_sessions_table_version"] = self._resolved_sessions_table_version().value
            plan = self._event_match_plan
            if plan is not None and plan.filter_count:
                listing_tags["replay_event_query_strategy"] = plan.strategy
                listing_tags["replay_event_filter_count"] = plan.filter_count
                listing_tags["replay_event_query_property_filter_count"] = plan.property_filter_count
                listing_tags["replay_combined_event_query_eligible"] = plan.combined_eligible
                listing_tags["replay_event_query_operand"] = self._query.operand
                listing_tags["replay_event_query_range_days"] = (
                    self.query_date_range.date_to() - self.query_date_range.date_from()
                ).total_seconds() / 86400
            with tags_context(**listing_tags):
                paginated_response = self._paginator.execute_hogql_query(
                    # TODO I guess the paginator needs to know how to handle union queries or all callers are supposed to collapse them or .... 🤷
                    query=cast(ast.SelectQuery, query),
                    team=self._team,
                    user=self._user,
                    query_type="SessionRecordingListQuery",
                    modifiers=self._execution_modifiers,
                    settings=HogQLGlobalSettings(**settings_args),
                )

        # After the results are in, check whether the exclusion blocklist hit its row cap,
        # because past the cap the query silently under-excludes. No-op without negated entities, and
        # nothing to probe when the caller excluded against its own rows instead, where the scoped
        # query is bounded by the ids it was given rather than by the cap.
        if not self._skip_negative_blocklists:
            # Under recording scope the probe re-runs the blocklist scan with its bounds join, so it
            # carries the scope tag too; without it the query log undercounts what the scope costs.
            probe_tags: dict[str, Any] = {}
            if self._query.event_match_scope == EventMatchScope.RECORDING:
                probe_tags["replay_event_match_scope"] = EventMatchScope.RECORDING.value
            with tags_context(**probe_tags):
                ReplayFiltersEventsSubQuery(
                    self._team,
                    self._query,
                    self._allow_event_property_expansion,
                    hogql_query_modifiers=self._execution_modifiers,
                ).check_negative_blocklist_truncation()

        with tracer.start_as_current_span("SessionRecordingListFromQuery._data_to_return"):
            next_cursor = None
            if isinstance(self._paginator, HogQLCursorPaginator):
                next_cursor = self._paginator.get_next_cursor()

            return SessionRecordingQueryResult(
                results=self._without_person_blocked_sessions(self._data_to_return(self._paginator.results)),
                has_more_recording=self._paginator.has_more(),
                timings=paginated_response.timings,
                next_cursor=next_cursor,
            )

    @tracer.start_as_current_span("SessionRecordingListFromQuery.get_query")
    def get_query(self):
        # Resolved before predicate construction, not just before the join: resolution can clear
        # the redundant test-account filters, which _where_predicates otherwise bakes in.
        self._resolve_experiment_exposure()
        parsed_query = parse_select(
            self.BASE_QUERY,
            {
                # Check if the most recent _timestamp is within five minutes of the current time
                # proxy for a live session
                "ongoing_selection": ast.Alias(
                    alias="ongoing",
                    expr=ast.CompareOperation(
                        left=ast.Call(name="max", args=[ast.Field(chain=["s", "_timestamp"])]),
                        right=ast.Constant(
                            # provided in a placeholder, so we can pass now from python to make tests easier 🙈
                            value=self._current_time() - timedelta(minutes=ONGOING_SESSION_WINDOW_MINUTES),
                        ),
                        op=ast.CompareOperationOp.GtEq,
                    ),
                ),
                "where_predicates": self._where_predicates(),
                "having_predicates": self._having_predicates() or ast.Constant(value=True),
                "python_now": ast.Constant(value=self._current_time()),
            },
        )
        if isinstance(parsed_query, ast.SelectSetQuery):
            raise Exception("replay does not support SelectSetQuery")

        if self._query.experiment_exposure is not None:
            self._join_experiment_exposure(parsed_query)

        # Include session_id as a tie-breaker for stable cursor-based pagination
        parsed_query.order_by = [
            self._order_by_clause(),
            ast.OrderExpr(
                expr=ast.Field(chain=["session_id"]),
                order=cast(Literal["ASC", "DESC"], self._query.order_direction or "DESC"),
            ),
        ]
        return parsed_query

    def _check_experiment_exposure_access(self) -> None:
        """Refuse the experiment-exposure filter for viewers the experiment denies, and for
        userless callers. Reached by the run() short-circuit too, which answers without ever
        resolving the linkage."""
        if self._query.experiment_exposure is None:
            return
        # Deferred: the experiments facade package imports posthog.api on init, which
        # circles back into this module through the replay-deletion temporal activities.
        from products.experiments.backend.facade.replay import validate_experiment_exposure_access  # noqa: PLC0415

        try:
            validate_experiment_exposure_access(self._team, self._user, self._query.experiment_exposure.experiment_id)
        except UserAccessControlError as error:
            # Only the /query pipeline renders UserAccessControlError; on the recordings API
            # it would surface as a 500, so translate to what DRF renders as a 403.
            raise PermissionDenied(str(error))

    def _resolve_experiment_exposure(self) -> None:
        """Resolve the experiment-exposure linkage once per query instance.

        run() resolves eagerly, but composition callers (to_query(), the replay-vision
        candidate query) consume get_query() without run(), so get_query() resolves too;
        the cached linkage keeps the resolution from running twice.
        """
        if self._query.experiment_exposure is None or self._experiment_exposure_linkage is not None:
            return
        self._check_experiment_exposure_access()
        # Deferred, for the same reason as in _check_experiment_exposure_access.
        from products.experiments.backend.facade.replay import resolve_exposure_linkage  # noqa: PLC0415

        self._experiment_exposure_linkage = resolve_exposure_linkage(
            self._team,
            experiment_id=self._query.experiment_exposure.experiment_id,
            variant=self._query.experiment_exposure.variant,
            variants=self._query.experiment_exposure.variants,
            in_session=bool(self._query.experiment_exposure.in_session),
        )
        if self._experiment_exposure_linkage.population_filters_test_accounts:
            # The exposure population already applies the team's test-account filters on the
            # exposure events, and the listing inner-joins to that population, so the
            # recordings-side copy would only rescan the whole events window to re-drop persons
            # the experiment's analysis counts. The query copy is cleared too, so everything
            # derived from it (scoped exclusion queries, blocklist probes) agrees with the
            # main query.
            self._test_account_filters = list(self._required_properties)
            self._query.filter_test_accounts = False

    def _join_experiment_exposure(self, parsed_query: ast.SelectQuery) -> None:
        """Restrict the list to sessions of persons exposed to the queried experiment.

        The joined subquery carries at most one row per distinct id, so the join never
        duplicates a session's rows; the INNER JOIN drops sessions of unexposed persons at
        the row level. A session recorded under several persons' distinct ids keeps only the
        exposed persons' rows, so its aggregates can shrink slightly; the session itself
        still correctly matches. The companion "session ended at or after first exposure"
        bound lives in `_having_predicates`, because end_time only exists after GROUP BY
        and a row-level bound would drop a qualifying session's pre-exposure rows, skewing
        start_time and the activity aggregates.
        """
        # Deferred: the experiments facade package imports posthog.api on init, which
        # circles back into this module through the replay-deletion temporal activities.
        from products.experiments.backend.facade.replay import (  # noqa: PLC0415
            exposed_distinct_ids_select,
            exposed_persons_select,
        )

        self._resolve_experiment_exposure()
        assert self._experiment_exposure_linkage is not None

        # The linkage's default candidate prefilter reads the team's whole distinct-id mapping to
        # find the ids of exposed persons, and on large teams that read is most of the listing's
        # cost. A pinned list can only ever join the distinct ids of the pinned sessions' rows,
        # so those rows nominate the candidates instead. The candidate select reuses the
        # listing's own session-scope predicates, so it always covers every row the join can
        # see, and the linkage still resolves each candidate's latest person over all of its
        # mapping rows. Unpinned lists keep the default: their sessions' distinct ids can cover
        # most of the mapping, and the replay scan then costs more than the mapping read it
        # replaces.
        candidate_distinct_ids: ast.SelectQuery | None = None
        if self._query.session_ids:
            candidate_distinct_ids = ast.SelectQuery(
                select=[ast.Field(chain=["s", "distinct_id"])],
                select_from=ast.JoinExpr(table=ast.Field(chain=["raw_session_replay_events"]), alias="s"),
                where=ast.And(exprs=self._session_scope_predicates()),
            )

        join = parsed_query.select_from
        assert join is not None
        while join.next_join is not None:
            join = join.next_join
        exposure_select = (
            exposed_persons_select(
                self._experiment_exposure_linkage,
                include_multiple_variant=False,
                candidate_distinct_ids=candidate_distinct_ids,
            )
            if self._project_exposure_variant
            # Same population either way: the persons select only adds the attribution columns.
            else exposed_distinct_ids_select(
                self._experiment_exposure_linkage, candidate_distinct_ids=candidate_distinct_ids
            )
        )
        join.next_join = ast.JoinExpr(
            # GLOBAL: the subquery scans events over the whole experiment window; without it,
            # every shard of the sharded replay table re-evaluates that scan independently.
            join_type="GLOBAL INNER JOIN",
            table=exposure_select,
            alias="exposure",
            constraint=ast.JoinConstraint(
                expr=ast.CompareOperation(
                    op=ast.CompareOperationOp.Eq,
                    left=ast.Field(chain=["exposure", "distinct_id"]),
                    right=ast.Field(chain=["s", "distinct_id"]),
                ),
                constraint_type="ON",
            ),
        )

    @tracer.start_as_current_span("SessionRecordingListFromQuery._order_by_clause")
    def _order_by_clause(self) -> ast.OrderExpr:
        # KLUDGE: we only need a default here because mypy is silly
        order_by = self._query.order.value if self._query.order else RecordingOrder.START_TIME
        direction = cast(Literal["ASC", "DESC"], self._query.order_direction or "DESC")

        return ast.OrderExpr(expr=ast.Field(chain=[order_by]), order=direction)

    @tracer.start_as_current_span("SessionRecordingListFromQuery.excluded_sessions_queries")
    def excluded_sessions_queries(self, session_ids: list[str]) -> list[ast.SelectQuery]:
        """The scoped counterpart to `skip_negative_blocklists`: which of `session_ids` are excluded.

        A caller that turns the in-query blocklists off must run these and drop what they return.
        They are built from the same preprocessed query this class filters with, so the two forms
        cannot answer for different windows or different property sets.

        Empty when nothing is excluded, which is also how a caller can tell it has nothing to run.
        """
        return [q for b in self._events_filter_builders() if (q := b.get_excluded_sessions_query(session_ids))]

    def matches_on_events(self) -> bool:
        """Whether any filter narrows sessions by their events, so `events_timestamp_floor` can cost results."""
        return any(b.get_queries_for_session_id_matching() for b in self._events_filter_builders())

    @tracer.start_as_current_span("SessionRecordingListFromQuery._without_person_blocked_sessions")
    def _without_person_blocked_sessions(self, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop fetched sessions whose person a negative person-property filter excludes.

        In PoE mode those filters are events-based, so a session with no events passes them even
        when its person matches the excluded value (the "filter out internal and test users" case).
        The check needs the fetched rows' distinct ids, so it runs after selection: the page can
        come back short, but the cursor comes from the unfiltered rows, so pagination skips
        nothing. A session is dropped when any of its replay rows' distinct ids resolves to a
        blocked person, matching the events blocklist's any-event semantics. Fail-open on error,
        which returns the page the listing already produced.
        """
        # Callers that set skip_negative_blocklists evaluate negative filters against the fetched
        # rows themselves, so the person check stays out of their way too.
        if not results or self._skip_negative_blocklists:
            return results

        page_distinct_ids = list({row["distinct_id"] for row in results if row.get("distinct_id")})
        if not page_distinct_ids:
            return results

        subqueries = [PersonsPropertiesSubQuery(self._team, self._query)]
        if self._test_account_filters:
            subqueries.append(
                PersonsPropertiesSubQuery(
                    self._team, test_account_scoped_query(self._query, self._test_account_filters)
                )
            )
        # Probe with the page's own ids: a None from every subquery means no negative person
        # filter applies, so neither the flag read nor the queries below are needed.
        if not any(sq.get_blocked_distinct_ids_query(page_distinct_ids) for sq in subqueries):
            return results
        if not is_person_property_check_enabled(self._team):
            return results

        try:
            session_distinct_ids = self._session_distinct_ids(results)
            all_distinct_ids = list({distinct_id for ids in session_distinct_ids.values() for distinct_id in ids})

            blocked_distinct_ids: set[str] = set()
            for subquery in subqueries:
                blocked_query = subquery.get_blocked_distinct_ids_query(all_distinct_ids)
                if blocked_query is None:
                    continue
                response = execute_hogql_query(
                    query=blocked_query,
                    team=self._team,
                    # Same user as the listing query, so per-user property restrictions apply here too.
                    user=self._user,
                    query_type="SessionRecordingListPersonPropertyCheck",
                    modifiers=self._execution_modifiers,
                    settings=self._person_check_query_settings(),
                )
                blocked_distinct_ids |= {row[0] for row in response.results or []}

            blocked_sessions = {
                session_id
                for session_id, distinct_ids in session_distinct_ids.items()
                if distinct_ids & blocked_distinct_ids
            }
        except Exception as e:
            capture_exception(e)
            return results

        if not blocked_sessions:
            return results
        return [row for row in results if row["session_id"] not in blocked_sessions]

    def _person_check_query_settings(self) -> HogQLGlobalSettings:
        """The caller's execution-time limit also bounds the post-fetch person check queries.

        A timeout must throw, not return partial rows: a partial blocked-id set would keep a
        blocked session without entering the fail-open exception handler.
        """
        if self._max_execution_time is not None:
            return HogQLGlobalSettings(max_execution_time=self._max_execution_time, timeout_overflow_mode="throw")
        return HogQLGlobalSettings(timeout_overflow_mode="throw")

    def _session_distinct_ids(self, results: list[dict[str, Any]]) -> dict[str, set[str]]:
        """Every distinct id the fetched sessions' replay rows were written under, per session id.

        The page carries one distinct id per session (`any(s.distinct_id)`), but a session
        recorded under several distinct ids must be excluded when any of them resolves to a
        blocked person. Bounded by the fetched rows' own time range, so the lookup stays on
        the table's date-first sort key.
        """
        query = parse_select(
            """
            SELECT session_id, distinct_id
            FROM raw_session_replay_events
            WHERE session_id IN {session_ids}
              AND min_first_timestamp >= {date_from}
              AND min_first_timestamp <= {date_to}
            GROUP BY session_id, distinct_id
            """,
            {
                "session_ids": ast.Constant(value=[row["session_id"] for row in results]),
                "date_from": ast.Constant(value=min(row["start_time"] for row in results)),
                "date_to": ast.Constant(value=max(row["end_time"] for row in results)),
            },
        )
        response = execute_hogql_query(
            query=query,
            team=self._team,
            user=self._user,
            query_type="SessionRecordingListPersonPropertyCheckDistinctIds",
            modifiers=self._execution_modifiers,
            settings=self._person_check_query_settings(),
        )
        session_distinct_ids: dict[str, set[str]] = {}
        for row in response.results or []:
            session_distinct_ids.setdefault(row[0], set()).add(row[1])
        return session_distinct_ids

    def _events_filter_builders(self) -> list[ReplayFiltersEventsSubQuery]:
        """Every builder that can contribute an events subquery: the query's own, plus test accounts."""
        builders = [ReplayFiltersEventsSubQuery(self._team, self._query, self._allow_event_property_expansion)]
        if self._test_account_filters:
            builders.append(
                ReplayFiltersEventsSubQuery(
                    self._team,
                    test_account_scoped_query(self._query, self._test_account_filters),
                    self._allow_event_property_expansion,
                )
            )
        return builders

    def _where_predicates(self) -> Union[ast.And, ast.Or]:
        exprs: list[ast.Expr] = []

        # When both distinct_ids and person_uuid are provided (e.g. person profile
        # replay tab), OR them together so we find:
        #   - sessions recorded under the known distinct_ids (covers replay-only
        #     sessions with no product analytics events), AND
        #   - sessions linked via person_id on the events table through POE (covers
        #     anonymous distinct IDs that aren't in person.distinct_ids yet)
        person_subexprs: list[ast.Expr] = []

        if self._query.distinct_ids:
            person_subexprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["distinct_id"]),
                    right=ast.Constant(value=self._query.distinct_ids),
                )
            )

        person_id_compare_operation = PersonsIdCompareOperation(self._team, self._query).get_operation()
        if person_id_compare_operation:
            person_subexprs.append(person_id_compare_operation)

        if len(person_subexprs) == 1:
            exprs.append(person_subexprs[0])
        elif len(person_subexprs) > 1:
            exprs.append(ast.Or(exprs=person_subexprs))

        exprs.extend(self._session_scope_predicates())

        # Exclude already-viewed recordings (the "hide viewed recordings" filter). Unlike session_ids,
        # an empty list means "exclude nothing", so we only add the predicate when there's something to exclude.
        if self._session_ids_to_exclude:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.NotIn,
                    left=ast.Field(chain=["session_id"]),
                    right=ast.Constant(value=self._session_ids_to_exclude),
                )
            )

        optional_exprs: list[ast.Expr] = []

        # if in PoE mode then we should be pushing person property queries into here
        events_sub_query_builder = ReplayFiltersEventsSubQuery(
            self._team,
            self._query,
            self._allow_event_property_expansion,
            sample_factor=self._events_sample_factor,
            events_timestamp_floor=self._events_timestamp_floor,
            resolve_group_properties=self._resolve_group_properties,
            user=self._user,
            group_key_budget=self._group_key_budget,
        )
        self._event_match_plan = events_sub_query_builder.get_session_id_match_plan(
            allow_combined_filters=self._allow_combined_event_filters
        )
        for events_sub_query in self._event_match_plan.queries:
            optional_exprs.append(
                ast.CompareOperation(
                    # this hits the distributed events table from the distributed session_replay_events table
                    # so we should use GlobalIn
                    # see https://clickhouse.com/docs/en/sql-reference/operators/in#distributed-subqueries
                    op=ast.CompareOperationOp.GlobalIn,
                    left=ast.Field(chain=["s", "session_id"]),
                    right=events_sub_query,
                )
            )

        # Negative property filters (NOT_ICONTAINS, IS_NOT, etc.) are handled via a blocklist:
        # find the small set of sessions that MATCH the positive form, then exclude them.
        # This avoids scanning all event-sessions which can exceed the LIMIT on high-traffic teams.
        negative_blocklist = (
            None if self._skip_negative_blocklists else events_sub_query_builder.get_negative_blocklist_query()
        )
        self.events_subqueries_sampled |= events_sub_query_builder.emitted_sampled_subquery
        if negative_blocklist:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GlobalNotIn,
                    left=ast.Field(chain=["s", "session_id"]),
                    right=negative_blocklist,
                )
            )

        # we want to avoid a join to persons since we don't ever need to select from them,
        # so we create our own persons sub query here
        # if PoE mode is on then this will be handled in the events subquery, and we don't need to do anything here
        person_subquery = PersonsPropertiesSubQuery(self._team, self._query).get_query()
        if person_subquery:
            optional_exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["s", "distinct_id"]),
                    right=person_subquery,
                )
            )

        cohort_subquery = CohortPropertyGroupsSubQuery(self._team, self._query).get_query()
        if cohort_subquery:
            optional_exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["s", "distinct_id"]),
                    right=cohort_subquery,
                )
            )

        # Session-scoped properties (e.g. $entry_utm_source) join to the sessions table
        # via property_to_expr's "replay" scope. They're stripped from `remaining_properties`
        # below to avoid the UnexpectedQueryProperties exception, so handle them here.
        session_properties = [p for p in (self._query.properties or []) if is_session_property(p)]
        if session_properties:
            optional_exprs.append(property_to_expr(session_properties, team=self._team, scope="replay"))

        remaining_properties = _strip_person_and_event_and_cohort_properties(self._query.properties)
        if remaining_properties:
            capture_exception(UnexpectedQueryProperties(remaining_properties))
            optional_exprs.append(property_to_expr(remaining_properties, team=self._team, scope="replay"))

        if self._query.console_log_filters:
            console_logs_where_exprs: list[ast.Expr] = [
                property_to_expr(
                    self.property_group_with_operand(self._query.console_log_filters),
                    team=self._team,
                )
            ]

            # Clamp the console logs subquery to the query's date range so we don't scan
            # the entire table (console logs are message-content filters, not key lookups,
            # and older partitions are tiered to object storage). Mirrors the ±1 day
            # buffer used by ReplayFiltersEventsSubQuery: logs can be emitted slightly
            # before a session's min_first_timestamp lands in the window and up to almost
            # 24 hours after a session that started within it.
            if self._query.date_from:
                console_logs_where_exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GtEq,
                        left=ast.Field(chain=["timestamp"]),
                        right=ast.Constant(value=self.query_date_range.date_from() - timedelta(days=1)),
                    )
                )
            if self._query.date_to:
                console_logs_where_exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.LtEq,
                        left=ast.Field(chain=["timestamp"]),
                        right=ast.Constant(value=self.query_date_range.date_to() + timedelta(days=1)),
                    )
                )

            # DISTINCT: this IN is promoted to GLOBAL IN, which ships the subquery's rows to every shard as
            # a temporary table; without it each matching log line adds a duplicate session id.
            console_logs_subquery = ast.SelectQuery(
                distinct=True,
                select=[ast.Field(chain=["log_source_id"])],
                select_from=ast.JoinExpr(table=ast.Field(chain=["console_logs_log_entries"])),
                where=ast.And(exprs=console_logs_where_exprs),
            )

            optional_exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["session_id"]),
                    right=console_logs_subquery,
                )
            )

        if optional_exprs:
            exprs.append(self.wrapped_with_query_operand(exprs=optional_exprs))

        # Test account filters are always AND'd regardless of the user's operand.
        # They need the same sub-query routing as user filters (person props need
        # a person sub-query, event props need an events sub-query, etc.), so we
        # build a minimal query with just the test account filters and AND operand.
        if self._test_account_filters:
            test_account_query = test_account_scoped_query(self._query, self._test_account_filters)

            test_account_events_builder = ReplayFiltersEventsSubQuery(
                self._team,
                test_account_query,
                self._allow_event_property_expansion,
                sample_factor=self._events_sample_factor,
                events_timestamp_floor=self._events_timestamp_floor,
                resolve_group_properties=self._resolve_group_properties,
                user=self._user,
                group_key_budget=self._group_key_budget,
            )
            for sub_q in test_account_events_builder.get_queries_for_session_id_matching():
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GlobalIn, left=ast.Field(chain=["s", "session_id"]), right=sub_q
                    )
                )
            test_account_negative_blocklist = (
                None if self._skip_negative_blocklists else test_account_events_builder.get_negative_blocklist_query()
            )
            self.events_subqueries_sampled |= test_account_events_builder.emitted_sampled_subquery
            if test_account_negative_blocklist:
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GlobalNotIn,
                        left=ast.Field(chain=["s", "session_id"]),
                        right=test_account_negative_blocklist,
                    )
                )

            person_sq = PersonsPropertiesSubQuery(self._team, test_account_query).get_query()
            if person_sq:
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.In, left=ast.Field(chain=["s", "distinct_id"]), right=person_sq
                    )
                )

            cohort_sq = CohortPropertyGroupsSubQuery(self._team, test_account_query).get_query()
            if cohort_sq:
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.In, left=ast.Field(chain=["s", "distinct_id"]), right=cohort_sq
                    )
                )

            # Fallback for hogql test account filters that don't reference an event/person
            # property (e.g. a raw expression on distinct_id). These don't fit any of the
            # sub-queries above, so apply them directly to the outer query via property_to_expr.
            test_account_remaining = _strip_person_and_event_and_cohort_properties(self._test_account_filters)
            if test_account_remaining:
                exprs.append(property_to_expr(test_account_remaining, team=self._team, scope="replay"))
            required_session = [p for p in self._required_properties if is_session_property(p)]
            if required_session:
                exprs.append(property_to_expr(required_session, team=self._team, scope="replay"))

        # The in-session narrowing composes with the exposure join rather than replacing it: the
        # join still decides who counts as exposed and bounds sessions to first exposure, this
        # predicate additionally requires the exposure evidence inside the session. GLOBAL for
        # the same reason as the join: the subquery scans events over the experiment window,
        # and without it every shard would re-evaluate that scan independently.
        if self._query.experiment_exposure is not None and self._query.experiment_exposure.in_session:
            # Deferred: the experiments facade package imports posthog.api on init, which
            # circles back into this module through the replay-deletion temporal activities.
            from products.experiments.backend.facade.replay import exposed_session_ids_select  # noqa: PLC0415

            self._resolve_experiment_exposure()
            assert self._experiment_exposure_linkage is not None
            # Evidence lives inside the sessions being listed, so scanning outside the query's own
            # range (with the ±1 day session buffer the console-logs subquery also uses) could only
            # nominate sessions the date predicates already exclude. Skipped when pinned session_ids
            # bypass the date window: the listing then admits sessions from outside the range,
            # so their evidence must stay in scope too.
            clamp = not self._bypass_date_window()
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GlobalIn,
                    left=ast.Field(chain=["s", "session_id"]),
                    right=exposed_session_ids_select(
                        self._experiment_exposure_linkage,
                        clamp_date_from=(
                            self.query_date_range.date_from() - timedelta(days=1)
                            if clamp and self._query.date_from
                            else None
                        ),
                        clamp_date_to=(
                            self.query_date_range.date_to() + timedelta(days=1)
                            if clamp and self._query.date_to
                            else None
                        ),
                    ),
                )
            )

        return ast.And(exprs=exprs)

    def _bypass_date_window(self) -> bool:
        # the replay-page list opts in so explicitly selected sessions are not hidden by the
        # default date range. comment-derived session_ids (see the recordings list view) stay windowed,
        # and event/person subqueries still scan within the date range either way.
        return (
            self._bypass_date_window_for_session_ids
            and isinstance(self._query.session_ids, list)
            and len(self._query.session_ids) > 0
            and not self._query.comment_text
        )

    def _session_scope_predicates(self) -> list[ast.Expr]:
        """The predicates that pick which replay rows are in scope: the pinned session ids and the date bound.

        Shared by the listing's WHERE and the experiment exposure join's candidate select, so the
        candidates can never cover fewer rows than the join sees.
        """
        exprs: list[ast.Expr] = []

        # we check for session_ids type not for truthiness since we want to allow empty lists
        if isinstance(self._query.session_ids, list):
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.In,
                    left=ast.Field(chain=["session_id"]),
                    right=ast.Constant(value=self._query.session_ids),
                )
            )

        if self._bypass_date_window():
            # bound at the longest retention period (5y) to keep partition pruning
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GtEq,
                    left=ast.Field(chain=["s", "min_first_timestamp"]),
                    right=ast.Constant(value=self._current_time() - relativedelta(years=5)),
                )
            )
        else:
            query_date_from = self.query_date_range.date_from()
            if query_date_from:
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.GtEq,
                        left=ast.Field(chain=["s", "min_first_timestamp"]),
                        right=ast.Constant(value=query_date_from),
                    )
                )

            query_date_to = self.query_date_range.date_to()
            if query_date_to:
                exprs.append(
                    ast.CompareOperation(
                        op=ast.CompareOperationOp.LtEq,
                        left=ast.Field(chain=["s", "min_first_timestamp"]),
                        right=ast.Constant(value=query_date_to),
                    )
                )

        return exprs

    @tracer.start_as_current_span("SessionRecordingListFromQuery._having_predicates")
    def _having_predicates(self) -> ast.Expr | None:
        exprs: list[ast.Expr] = [
            ast.CompareOperation(
                op=ast.CompareOperationOp.GtEq,
                left=ast.Field(chain=["expiry_time"]),
                right=ast.Constant(value=self._current_time()),
            ),
            # Exclude deleted recordings (crypto shredding)
            ast.CompareOperation(
                op=ast.CompareOperationOp.Eq,
                left=ast.Call(name="max", args=[ast.Field(chain=["s", "is_deleted"])]),
                right=ast.Constant(value=0),
            ),
        ]

        # `having_predicates` holds always-apply constraints (duration control, caller eligibility
        # baselines), so they're AND'd regardless of the user's operand.
        if self._query.having_predicates:
            exprs.append(property_to_expr(self._query.having_predicates, team=self._team, scope="replay"))

        # User filter-group recording filters (e.g. visited_page) follow the match-any/all operand.
        if self._operand_having_predicates:
            exprs.append(
                property_to_expr(
                    self.property_group_with_operand(self._operand_having_predicates),
                    team=self._team,
                    scope="replay",
                )
            )

        required_recording = [p for p in self._required_properties if getattr(p, "type", None) == "recording"]
        if required_recording:
            exprs.append(property_to_expr(required_recording, team=self._team, scope="replay"))

        exprs.extend(self._extra_having_predicates)

        # See _join_experiment_exposure for why this bound lives in HAVING. min() is safe
        # because the join carries at most one exposure row per distinct id.
        if self._query.experiment_exposure is not None:
            exprs.append(
                ast.CompareOperation(
                    op=ast.CompareOperationOp.GtEq,
                    left=ast.Field(chain=["end_time"]),
                    right=ast.Call(name="min", args=[ast.Field(chain=["exposure", "first_exposure_time"])]),
                )
            )

        return ast.And(exprs=exprs)
