import uuid
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from typing import Any, Literal

from django.utils import timezone

import structlog
from rest_framework.exceptions import ValidationError

from posthog.schema import (
    BiasRisk,
    CachedExperimentExposureQueryResponse,
    DateRange,
    ExperimentExposureHealthCheck,
    ExperimentExposureHealthCheckKey,
    ExperimentExposureHealthCheckRule,
    ExperimentExposureHealthCheckStatus,
    ExperimentExposureHealthFinding,
    ExperimentExposureHealthFindingActionKind,
    ExperimentExposureHealthFindingCode,
    ExperimentExposureHealthFindingSeverity,
    ExperimentExposureHealthRuleMinimum,
    ExperimentExposureHealthRuleSide,
    ExperimentExposureHealthValueKey,
    ExperimentExposureQuery,
    ExperimentExposureQueryResponse,
    ExperimentExposureTimeSeries,
    ExperimentWarehouseNativeExposureConfig,
    ExperimentWarehouseNativeRowsLeftOut,
    HogQLQueryResponse,
    IntervalType,
    MultipleVariantHandling,
    SampleRatioMismatch,
)

from posthog.hogql import ast
from posthog.hogql.constants import HogQLGlobalSettings
from posthog.hogql.errors import ExposedHogQLError
from posthog.hogql.parser import parse_select
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.query_tagging import Product, get_query_tags, tag_queries, tags_context
from posthog.dataclasses import frozen
from posthog.exceptions import ClickHouseQueryTimeOut
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import QueryRunner
from posthog.hogql_queries.utils.query_date_range import MAX_DATE_BUCKETS, QueryDateRange
from posthog.hogql_queries.utils.timestamp_utils import UNFILTERED_EARLIEST_TIMESTAMP_FLOOR
from posthog.models.team.extensions import get_or_create_team_extension
from posthog.models.user import User
from posthog.utils import ensure_utc, get_safe_cache, safe_cache_set

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    split_restricted_property_names,
)
from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.analytics_platform.backend.lazy_computation.lazy_computation_executor import LazyComputationResult
from products.experiments.backend.facade.contracts import (
    ExperimentHealth,
    ExperimentHealthCheckKey,
    ExperimentHealthCheckRule,
    ExperimentHealthReaderAccess,
    ExperimentHealthRuleTest,
)
from products.experiments.backend.facade.warehouse_native_access import WAREHOUSE_NATIVE_QUERY_STATUS_LABEL_PREFIX
from products.experiments.backend.health.checks.bias_risk import evaluate_bias_risk
from products.experiments.backend.health.checks.filtered_exposures import reads_share_kept_by_test_account_filter
from products.experiments.backend.health.checks.srm import (
    TOP_SEGMENT_VALUES,
    reads_flag_history,
    reads_segments,
    sample_ratio_test,
    segments_first_exposed_after,
)
from products.experiments.backend.health.checks.zero_exposures import (
    FLAG_CALLS_WINDOW_HOURS,
    reads_exposed_without_test_account_filter,
    reads_flag_calls_by_library,
)
from products.experiments.backend.health.context import (
    BillingLimits,
    ExposureSegment,
    ExposureTotals,
    LibraryFlagCalls,
    flag_calls_readable,
    load_billing_limits,
    load_health_context,
)
from products.experiments.backend.health.exposure_gate import load_split_history
from products.experiments.backend.health.registry import (
    EXPOSURE_HEALTH_CHECKS,
    WAREHOUSE_NATIVE_EXPOSURE_HEALTH_CHECKS,
    evaluate as evaluate_health,
    not_checked_health,
    runs_on,
)
from products.experiments.backend.health.skips import NOT_ON_FLAG_RULE
from products.experiments.backend.hogql_queries import MULTIPLE_VARIANT_KEY
from products.experiments.backend.hogql_queries.base_query_utils import (
    analysis_window,
    analysis_window_end,
    rule_for_query,
)
from products.experiments.backend.hogql_queries.error_handling import experiment_error_handler
from products.experiments.backend.hogql_queries.experiment_exposure_query_builder import ExposureSegmentDimension
from products.experiments.backend.hogql_queries.experiment_query_builder import (
    ExperimentQueryBuilder,
    ExposureQueryParams,
    get_exposure_config_params_for_builder,
)
from products.experiments.backend.hogql_queries.experiment_query_runner import ExperimentResultsCacheMixin
from products.experiments.backend.hogql_queries.exposure_query_logic import (
    aggregates_by_group,
    applies_test_account_filters,
    get_entity_key,
    get_multiple_variant_handling_from_experiment,
    has_positive_test_account_filter,
    normalize_to_exposure_criteria,
    rule_exposure_criteria_error,
)
from products.experiments.backend.hogql_queries.exposures_precompute import ExposuresPrecompute
from products.experiments.backend.models.experiment import Experiment, exposure_flag_key
from products.experiments.backend.models.team_experiments_config import TeamExperimentsConfig
from products.experiments.backend.warehouse_native_query_builder import WarehouseNativeQueryBuilder
from products.experiments.backend.warehouse_native_sources import (
    refuse_anonymous_warehouse_native_reader,
    validate_experiment_warehouse_native_sources,
    validate_warehouse_native_sources_for_runner,
)
from products.feature_flags.backend.facade.edits import parse_variants
from products.feature_flags.backend.facade.flag_calls import FlagCalls

logger = structlog.get_logger(__name__)

QUERY_ROW_LIMIT = 5000  # The result has one row per (day, variant) pair
# The queries that explain a health finding scan the exposure events. A timeout keeps the finding without the
# explanation, so it must not hold up the exposure answer as long as its own query can.
HEALTH_QUERY_TIMEOUT_SECONDS = 60
# The page recalculates the exposures on a forced refresh, and on every entry while few users are exposed. The queries
# that explain a finding must not repeat their scan each time.
HEALTH_QUERY_CACHE_SECONDS = 60 * 60
# The properties that the scan of the flag's calls reads. One that the reader can't access reads as empty, which would
# name a wrong cause, so the scan doesn't run then.
_FLAG_CALLS_SCANNED_PROPERTIES = frozenset(
    {
        "$lib",
        "$lib_version",
        "$feature_flag_config_version",
        "$feature_flag_rule_id",
        "$feature_flag_reason_code",
    }
)
# Most exposure health checks read the flag's calls and the exposure events. A warehouse has neither.
NOT_ON_WAREHOUSE_NATIVE = "Couldn't check because the exposures come from a warehouse, which isn't supported yet"


@frozen
class ExposureDayCount:
    """The entities first exposed to one variant on one day, as the warehouse counted them."""

    day: date
    variant: str
    count: int


def build_experiment_exposure_query(experiment: Experiment) -> ExperimentExposureQuery:
    """The exposure query of an experiment over its own window. Backend callers build it here, so callers with the same
    access to the flag's history share one cache entry. The page builds its own, with the whole flag, so it caches
    apart."""
    feature_flag = experiment.feature_flag
    # The FK gives a model instance, and the query field is a pydantic type with no
    # attribute-based validation, so it must be serialized first.
    experiment_holdout = experiment.holdout
    holdout = (
        {"id": experiment_holdout.id, "name": experiment_holdout.name, "filters": experiment_holdout.filters}
        if experiment_holdout is not None
        else None
    )
    return ExperimentExposureQuery(
        experiment_id=experiment.id,
        experiment_name=experiment.name,
        feature_flag={"key": feature_flag.key, "filters": feature_flag.filters},
        start_date=experiment.start_date.isoformat() if experiment.start_date else None,
        end_date=experiment.end_date.isoformat() if experiment.end_date else None,
        exposure_criteria=experiment.exposure_criteria,
        holdout=holdout,
    )


class ExperimentExposuresQueryRunner(ExperimentResultsCacheMixin, QueryRunner):
    query: ExperimentExposureQuery
    cached_response: CachedExperimentExposureQueryResponse

    def __init__(
        self, *args, error_event_context: str | None = "ui", bypass_warehouse_access_control: bool = False, **kwargs
    ) -> None:
        super().__init__(*args, **kwargs)
        # Same contract as ExperimentQueryRunner.__init__: tags the terminal error event, and None keeps it silent.
        self.error_event_context = error_event_context
        # A background run has no user. Without the bypass a project that enforces warehouse table access refuses
        # the exposure statement, as it would a metric statement.
        self.bypass_warehouse_access_control = bypass_warehouse_access_control
        # The user id and whether that user may read the flag's history.
        self._flag_history_access: tuple[int, bool] | None = None
        self._precomputed_exposures: LazyComputationResult | None = None

        if not self.query.experiment_id:
            raise ValidationError("experiment_id is required")

        feature_flag_key = self.query.feature_flag.get("key")
        if not isinstance(feature_flag_key, str) or not feature_flag_key:
            raise ValidationError("feature_flag key is required")
        self.exposure_criteria = self.query.exposure_criteria
        criteria = normalize_to_exposure_criteria(self.exposure_criteria)
        exposure_config = criteria.exposure_config if criteria else None
        # A warehouse-native exposure runs in the customer's warehouse. It has no ClickHouse query and no precompute.
        self.warehouse_native_exposure: ExperimentWarehouseNativeExposureConfig | None = (
            exposure_config if isinstance(exposure_config, ExperimentWarehouseNativeExposureConfig) else None
        )
        if self.warehouse_native_exposure is not None:
            refuse_anonymous_warehouse_native_reader(self.user)
        # What the warehouse-native statements left out. Only that path sets it.
        self._rows_left_out: ExperimentWarehouseNativeRowsLeftOut | None = None

        try:
            self.experiment = Experiment.objects.on_exact_team(self.team.id).get(id=self.query.experiment_id)
        except Experiment.DoesNotExist:
            raise ValidationError(f"Experiment with id {self.query.experiment_id} not found")
        self._rule = rule_for_query(self.experiment)
        self.feature_flag_key: str = exposure_flag_key(self.experiment.feature_flag, self._rule)
        # Read from the DB flag, not the query dict, because callers pass different feature_flag
        # shapes (full flag object or bare filters). A missed group index would bypass the
        # group-aggregation precompute gate below.
        self.group_type_index = (self.experiment.feature_flag.filters or {}).get("aggregation_group_type_index")
        if self._rule is not None:
            # The runner reads the criteria from the query, so those are the ones the rule analysis must accept.
            criteria_error = rule_exposure_criteria_error(self.exposure_criteria)
            if criteria_error is not None:
                raise ValidationError(criteria_error)
            self.group_type_index = self._rule.assign_variant_by

        # The analysis window comes from the query, not live model state. The result is cached under
        # a key hashed from self.query (see get_cache_payload), so the computed window must match the
        # window the query declares. Otherwise the key can describe a window the result was not
        # computed for. A running experiment serializes end_date=None, which expands to now() here.
        # The expansion does not change self.query, so the moving instant stays out of the cache key
        # and the cache TTL governs refresh.
        self.window_start = datetime.fromisoformat(self.query.start_date) if self.query.start_date else None
        self.window_end_date = datetime.fromisoformat(self.query.end_date) if self.query.end_date else None
        # The window comes from the request, and every day in it costs one row per variant in _fill_date_gaps and one
        # precompute window. The checks run before any timezone conversion, which raises OverflowError near year 1 or 9999.
        latest_allowed = datetime.now(UTC) + timedelta(days=1)
        if self.window_start is not None and ensure_utc(self.window_start) < UNFILTERED_EARLIEST_TIMESTAMP_FLOOR:
            raise ValidationError("The experiment start date is before 2015. Set a later start date.")
        if self.window_start is not None and ensure_utc(self.window_start) > latest_allowed:
            raise ValidationError("Exposures can't be calculated for a start date in the future.")
        if self.window_end_date is not None and ensure_utc(self.window_end_date) < UNFILTERED_EARLIEST_TIMESTAMP_FLOOR:
            raise ValidationError("The experiment end date is before 2015. Set a later end date.")
        if self.window_end_date is not None and ensure_utc(self.window_end_date) > latest_allowed:
            raise ValidationError(
                "Exposures can't be calculated for an end date in the future. Clear the end date to see exposures while the experiment runs."
            )
        try:
            query_as_of = datetime.fromisoformat(self.query.as_of) if self.query.as_of else None
        except ValueError:
            raise ValidationError("as_of must be an ISO 8601 timestamp")
        if query_as_of is not None:
            # as_of is compared with start_date and end_date, and a naive value on either side raises a TypeError.
            if query_as_of.tzinfo is None:
                raise ValidationError("as_of must include a timezone offset")
            if any(d is not None and d.tzinfo is None for d in (self.window_start, self.window_end_date)):
                raise ValidationError("start_date and end_date must include a timezone offset when as_of is set")
            # An as_of before start_date belongs to a recalculation of an earlier start date.
            if self.window_start is not None and query_as_of < self.window_start:
                query_as_of = None
        now = datetime.now(UTC)
        # _fill_date_gaps emits one row per day up to the window end, so a far-future as_of would allocate millions.
        self.as_of = min(query_as_of, now) if query_as_of else self.window_end_date or now

        # Holdout is intentionally not appended: holdout users were never exposed to
        # the experiment, so they don't belong in the exposure chart. self.query.holdout
        # is still consulted by _calculate_srm for the holdout-adjusted rollout math.
        self.excluded_variants = set(self.experiment.excluded_variants or [])
        multivariate_data = self._multivariate_data()
        self.variants = [
            variant.get("key")
            for variant in multivariate_data.get("variants", [])
            if variant.get("key") not in self.excluded_variants
        ]
        # No variants means the exposure SQL (`variant IN {variants}`) matches nothing. For a
        # running experiment that is a broken flag, so raise instead of rendering an empty chart
        # that reads as "no exposures". A stopped or draft experiment can legitimately keep a flag
        # that was later changed to boolean, so it falls through to an empty result.
        if not multivariate_data.get("variants") and self.experiment.is_running:
            raise ValidationError(
                "This experiment's feature flag has no variants. Restore the flag's variants to see exposure data."
            )

        if self.window_start is not None:
            window_start = ensure_utc(self.window_start).astimezone(UTC)
            window_end = ensure_utc(self.window_end_date or latest_allowed).astimezone(UTC)
            if window_end < window_start:
                raise ValidationError("The experiment end date is before its start date.")
            # _fill_date_gaps counts team-local calendar days, which can span one more day than the UTC dates.
            window_days = (window_end.date() - window_start.date()).days + 2
            # The variants come from the request too, and _fill_date_gaps adds one more series for $multiple.
            if window_days * (len(self.variants) + 1) > MAX_DATE_BUCKETS:
                raise ValidationError("The exposure query has too many variants for its date range.")

        self.date_range = self._get_date_range()
        self.date_range_query = QueryDateRange(
            date_range=self.date_range,
            team=self.team,
            interval=IntervalType.DAY,
            now=datetime.now(),
        )

    def _multivariate_data(self) -> dict[str, Any]:
        """The variants and their split, in the `multivariate` shape of a v1 flag. A rule-linked experiment
        reads its rule. A legacy experiment reads the flag that the query carries."""
        if self._rule is not None:
            return {"variants": self._rule.variants}
        return (self.query.feature_flag.get("filters") or {}).get("multivariate") or {}

    def _get_date_range(self) -> DateRange:
        return analysis_window(self.window_start, self.window_end_date, self.team, self.as_of)

    @cached_property
    def _exposures_precompute(self) -> ExposuresPrecompute:
        return ExposuresPrecompute(
            team=self.team,
            team_experiments_config=get_or_create_team_extension(self.team, TeamExperimentsConfig),
            experiment=self.experiment,
            window_start=self.window_start,
            window_end=analysis_window_end(self.window_end_date, self.as_of),
            exposure_criteria=self.exposure_criteria,
            cohort_filter_sources=(),
            precomputation_mode=None,
            is_data_warehouse_query=False,
            group_type_index=self.group_type_index,
            is_rule_linked=self._rule is not None,
        )

    def _exposures_precompute_applicable(self) -> bool:
        return self.warehouse_native_exposure is None and self._exposures_precompute.applicable

    def _ensure_exposures_precomputed(self, builder: ExperimentQueryBuilder) -> LazyComputationResult:
        return self._exposures_precompute.ensure_precomputed(builder)

    def _query_builder(self, exposure_params: ExposureQueryParams) -> ExperimentQueryBuilder:
        return ExperimentQueryBuilder(
            team=self.team,
            feature_flag_key=self.feature_flag_key,
            exposure_config=exposure_params.exposure_config,
            filter_test_accounts=exposure_params.filter_test_accounts,
            multiple_variant_handling=exposure_params.multiple_variant_handling,
            variants=self.variants,
            date_range_query=self.date_range_query,
            entity_key=get_entity_key(self.group_type_index),
            activation_config=exposure_params.activation_config,
            feature_flag_rule_id=self._rule.rule_id if self._rule is not None else None,
        )

    def _exposures_data_until(self) -> datetime:
        if self._precomputed_exposures is not None:
            return self._exposures_precompute.data_until(self._precomputed_exposures)
        # A query can end up to a day in the future, and the scan reads the events up to now.
        return min(ensure_utc(analysis_window_end(self.window_end_date, self.as_of)), datetime.now(UTC))

    def _get_exposure_query(self, exposure_params: ExposureQueryParams) -> ast.SelectQuery:
        builder = self._query_builder(exposure_params)

        # TODO: Add a query-level precomputation_mode override for ExperimentExposureQuery. The main
        # runner lets PrecomputationMode.PRECOMPUTED bypass the duration gate. This path has no such
        # override, so callers cannot force precomputation for an experiment below the minimum duration.
        if self._exposures_precompute_applicable():
            try:
                with tags_context(experiment_query_surface="precompute_build", experiment_precompute_table="exposures"):
                    result = self._ensure_exposures_precomputed(builder)
                if result.ready:
                    job_ids = [str(job_id) for job_id in result.job_ids]
                    tag_queries(experiment_exposures_path="precomputed")
                    self._precomputed_exposures = result
                    return builder.get_daily_exposures_from_precomputed(job_ids)
                else:
                    logger.warning("exposure_lazy_computation_not_ready", experiment_id=self.experiment.id)
            except Exception:
                logger.exception("exposure_lazy_computation_failed", experiment_id=self.experiment.id)

        tag_queries(experiment_exposures_path="direct_scan")
        return builder.get_exposure_timeseries_query(with_library=True)

    def _calculate_srm(self, total_exposures: dict[str, int]) -> SampleRatioMismatch | None:
        """Chi-squared goodness-of-fit test of the observed variant counts against the rollout
        percentages. Returns None when there is too little data."""
        multivariate_data = self._multivariate_data()
        variants_config = multivariate_data.get("variants", [])

        if not variants_config or not total_exposures:
            return None

        rollout_percentages: dict[str, float] = {}
        for variant_config in variants_config:
            key = variant_config.get("key")
            pct = variant_config.get("rollout_percentage", 0)
            if key:
                rollout_percentages[key] = pct

        # Holdout reduces the share available to the exposed variants. Rescale
        # the variant rollouts to reflect what's expected among exposed users
        # (which is what total_exposures measures). The holdout itself is dropped:
        # it never appears in total_exposures (the exposure query excludes it from
        # the WHERE IN clause), so including it in the chi-square would compare
        # observed=0 to expected>0 and falsely trigger SRM.
        if self.query.holdout:
            holdout_filters = self.query.holdout.filters
            holdout_pct = (
                holdout_filters[0].rollout_percentage
                if holdout_filters and holdout_filters[0].rollout_percentage is not None
                else 0
            )

            if holdout_pct > 0:
                scale = (100 - holdout_pct) / 100
                rollout_percentages = {k: v * scale for k, v in rollout_percentages.items()}

        # excluded_variants are not in the exposure chart, so they must not enter the chi-square.
        rollout_percentages = {k: v for k, v in rollout_percentages.items() if k not in self.excluded_variants}

        return sample_ratio_test(
            total_exposures,
            {key: pct for key, pct in rollout_percentages.items() if pct > 0 and key != MULTIPLE_VARIANT_KEY},
        )

    def _evaluate_bias_risk(
        self, total_exposures: dict[str, int], multiple_variant_handling: MultipleVariantHandling
    ) -> BiasRisk | None:
        # After the end the flag often holds the shipped decision, not the split that the data
        # was collected under. The warning also has no action after the experiment stops,
        # because both of its CTAs only apply while it runs.
        # Read the end from the query (the cache key), so that the running/stopped decision
        # matches the cached window.
        if self.window_end_date is not None:
            return None
        multivariate_data = self._multivariate_data()
        return evaluate_bias_risk(
            variants=parse_variants(multivariate_data.get("variants")),
            excluded_variant_keys=self.excluded_variants,
            multiple_variant_handling=multiple_variant_handling,
            total_exposures=total_exposures,
        )

    def _can_read_flag_history(self) -> bool:
        # The flag's history stays behind the flag's own access controls and, for a token, the `activity_log:read`
        # scope, as on the health endpoint. A query runner can't see a token's scopes, so a request with any token reads
        # no history, and neither does a userless run or a principal that is not a user.
        if not isinstance(self.user, User) or get_query_tags().access_method is not None:
            return False
        # The cache key asks on every run, and each check loads the project's access rules.
        if self._flag_history_access is None or self._flag_history_access[0] != self.user.pk:
            try:
                readable = UserAccessControl(user=self.user, team=self.team).check_access_level_for_object(
                    self.experiment.feature_flag, required_level="viewer"
                )
            except Exception as error:
                # The answer feeds the cache key, so a failure here would fail the exposure query.
                capture_exception(error)
                readable = False
            self._flag_history_access = (self.user.pk, readable)
        return self._flag_history_access[1]

    def _reader_access(self) -> ExperimentHealthReaderAccess | None:
        """What the reader may read for the health checks. None when their property access rules failed to load."""
        try:
            restrictions = get_restricted_properties_with_group_type_index_for_team(
                user=self.user if isinstance(self.user, User) else None, team_id=self.team.pk
            )
        except Exception as error:
            # The exposure answer must not fail for the inputs that only explain some findings.
            capture_exception(error)
            return None
        return ExperimentHealthReaderAccess(
            can_read_flag_history=self._can_read_flag_history(),
            # The reader is already querying the exposure events.
            can_query_events=True,
            denied_event_properties=split_restricted_property_names(restrictions).event,
            restricted_properties=frozenset(restrictions),
        )

    @cached_property
    def _billing_limits(self) -> BillingLimits | None:
        # A limit in force now says nothing about the run of an ended experiment.
        if not self.experiment.is_running:
            return None
        return load_billing_limits(self.team)

    def _evaluate_health(self, exposures: ExposureTotals, exposure_params: ExposureQueryParams) -> ExperimentHealth:
        reader_access = self._reader_access()
        # The cache key carries the reader's property access rules, so an answer that depends on them is not shared
        # with a reader who has other rules.
        context = load_health_context(
            self.experiment,
            exposures,
            can_read_flag_history=self._can_read_flag_history(),
            can_read_flag_calls=reader_access is not None and flag_calls_readable(reader_access),
            billing_limits=self._billing_limits,
        )
        runs = {check.key for check in EXPOSURE_HEALTH_CHECKS if runs_on(check, context)}
        if ExperimentHealthCheckKey.SRM in runs and reads_flag_history(context) and reader_access is not None:
            context = replace(context, flag_history=load_split_history(self.experiment, reader_access=reader_access))
        # These queries run for every reader, a userless run included. The findings depend on them, and the cache key
        # doesn't say who computed the answer, so every reader with the same key shares it.
        if ExperimentHealthCheckKey.SRM in runs and reads_segments(context):
            segments = self._segments(exposure_params, segments_first_exposed_after(context))
            exposures = replace(exposures, segments=segments)
            context = replace(context, exposures=exposures)
        # On a rule, `zero_exposures` names most causes from the flag's calls by SDK version. The scan comes before the
        # count without the test account filter, which `zero_exposures` asks for only once the calls show that the
        # rule answered them.
        if (
            ExperimentHealthCheckKey.ZERO_EXPOSURES in runs
            and reads_flag_calls_by_library(context)
            and reader_access is not None
            and not reader_access.denied_event_properties & _FLAG_CALLS_SCANNED_PROPERTIES
        ):
            exposures = replace(exposures, flag_calls_by_library=self._flag_calls_by_library())
            context = replace(context, exposures=exposures)
        if exposures.filters_test_accounts and (
            (ExperimentHealthCheckKey.ZERO_EXPOSURES in runs and reads_exposed_without_test_account_filter(context))
            or (
                ExperimentHealthCheckKey.TEST_ACCOUNT_FILTER_REMOVES_EXPOSURES in runs
                and reads_share_kept_by_test_account_filter(context)
            )
        ):
            exposed = self._exposed_without_test_account_filter(exposure_params)
            context = replace(context, exposures=replace(exposures, exposed_without_test_account_filter=exposed))
        return evaluate_health(context, EXPOSURE_HEALTH_CHECKS)

    def _evaluate_warehouse_native_health(self, exposures: ExposureTotals) -> ExperimentHealth:
        """The checks that read the counts of a warehouse-native run. The other exposure checks keep "not checked",
        in the order of the list, so the page shows every check once."""
        if self._rule is not None:
            return not_checked_health(EXPOSURE_HEALTH_CHECKS, NOT_ON_FLAG_RULE)
        # The query's criteria ran, so the context says so even when the stored criteria differ.
        context = replace(load_health_context(self.experiment, exposures), warehouse_native_exposures=True)
        checked = evaluate_health(context, WAREHOUSE_NATIVE_EXPOSURE_HEALTH_CHECKS)
        unchecked = {
            check.key: check for check in not_checked_health(EXPOSURE_HEALTH_CHECKS, NOT_ON_WAREHOUSE_NATIVE).checks
        }
        unchecked.update({check.key: check for check in checked.checks})
        return ExperimentHealth(findings=checked.findings, checks=tuple(unchecked.values()))

    def _segments(
        self, exposure_params: ExposureQueryParams, first_exposed_after: date | None
    ) -> tuple[ExposureSegment, ...] | None:
        cache_key = self._health_query_cache_key(
            "exposure_segments",
            {
                "variants": self.variants,
                "group_type_index": self.group_type_index,
                "top_values": TOP_SEGMENT_VALUES,
                "first_exposed_after": first_exposed_after.isoformat() if first_exposed_after else None,
            },
        )
        cached = get_safe_cache(cache_key)
        if cached is not None:
            rows = cached["rows"]
        else:
            query = self._query_builder(exposure_params).get_exposure_segments_query(
                TOP_SEGMENT_VALUES, first_exposed_after
            )
            rows = self._run_health_query("ExperimentExposureSegmentsQuery", query)
            safe_cache_set(cache_key, {"rows": rows}, HEALTH_QUERY_CACHE_SECONDS)
        if rows is None:
            return None
        exposed: dict[tuple[str, str, str], dict[str, int]] = {}
        for dimension, library, segment, variant, count in rows:
            exposed.setdefault((dimension, library, segment), {})[variant] = int(count)
        return tuple(
            ExposureSegment(
                dimension=ExposureSegmentDimension(dimension),
                value=segment,
                exposed_by_variant=counts,
                library=library or None,
            )
            for (dimension, library, segment), counts in exposed.items()
        )

    def _exposed_without_test_account_filter(self, exposure_params: ExposureQueryParams) -> int | None:
        cache_key = self._health_query_cache_key(
            "exposed_without_test_account_filter",
            {"variants": self.variants, "group_type_index": self.group_type_index},
        )
        cached = get_safe_cache(cache_key)
        if cached is not None:
            return cached["exposed"]
        query = self._query_builder(replace(exposure_params, filter_test_accounts=False)).get_exposed_count_query()
        rows = self._run_health_query("ExperimentExposuresWithoutTestAccountFilterQuery", query)
        exposed = None if rows is None else int(rows[0][0]) if rows else 0
        # The cache keeps a failed count too, so a project that hits the timeout doesn't wait for it on every entry.
        safe_cache_set(cache_key, {"exposed": exposed}, HEALTH_QUERY_CACHE_SECONDS)
        return exposed

    def _flag_calls_by_library(self) -> tuple[LibraryFlagCalls, ...] | None:
        """The calls of the flag in the last days of the run, by SDK version. Only a rule-linked experiment reads them."""
        rule = self._rule
        start_date = self.experiment.start_date
        if rule is None or rule.rule_id is None or start_date is None:
            return None
        window_end = min(timezone.now(), self.experiment.end_date or timezone.now())
        window_start = max(start_date, window_end - timedelta(hours=FLAG_CALLS_WINDOW_HOURS))
        cache_key = self._health_query_cache_key(
            "flag_calls_by_library", {"rule_id": rule.rule_id, "flag_key": self.feature_flag_key}
        )
        cached = get_safe_cache(cache_key)
        if cached is not None:
            return None if cached["calls"] is None else tuple(LibraryFlagCalls(**row) for row in cached["calls"])
        flag_calls = FlagCalls.of(self.team)
        # A call carries the rule ID of whichever rule answered it, and none when no rule did, so the config version
        # and the reason code also mark an SDK version that reads flags with rules. The SDK versions whose calls the
        # rule answered sort first, then those that read rules, so that the limit drops neither the calls that name a
        # rule cause nor those that rule out the SDK cause.
        query = parse_select(
            """
            SELECT
                library,
                version,
                count() AS calls,
                countIf(config_version != '' OR rule_id != '' OR reason_code != '') AS calls_reading_rules,
                countIf(rule_id = {rule_id}) AS rule_calls,
                countIf(rule_id = {rule_id} AND reason_code = 'experiment_paused') AS rule_paused_calls,
                countIf(
                    rule_id = {rule_id} AND reason_code IN ('experiment_paused', 'holdout', 'rollout_miss')
                ) AS rule_calls_without_variant
            FROM (
                SELECT
                    ifNull(toString(properties.$lib), '') AS library,
                    ifNull(toString(properties.$lib_version), '') AS version,
                    ifNull(toString(properties.$feature_flag_config_version), '') AS config_version,
                    lower(ifNull(toString(properties.$feature_flag_rule_id), '')) AS rule_id,
                    ifNull(toString(properties.$feature_flag_reason_code), '') AS reason_code
                FROM {table}
                WHERE {only_calls}
                    AND {flag_key_field} = {flag_key}
                    AND timestamp >= {window_start} AND timestamp < {window_end}
            )
            GROUP BY library, version
            ORDER BY rule_calls > 0 DESC, calls_reading_rules > 0 DESC, calls DESC
            LIMIT 100
            """,
            placeholders={
                "table": ast.Field(chain=list(flag_calls.table)),
                "only_calls": flag_calls.only_calls,
                "flag_key_field": flag_calls.flag_key,
                "flag_key": ast.Constant(value=self.feature_flag_key),
                "rule_id": ast.Constant(value=rule.rule_id.lower()),
                "window_start": ast.Constant(value=window_start),
                "window_end": ast.Constant(value=window_end),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        rows = self._run_health_query("ExperimentFlagCallsByLibraryQuery", query)
        calls = (
            None
            if rows is None
            else tuple(
                LibraryFlagCalls(
                    library=row[0],
                    version=row[1],
                    calls=int(row[2]),
                    calls_reading_rules=int(row[3]),
                    rule_calls=int(row[4]),
                    rule_paused_calls=int(row[5]),
                    rule_calls_without_variant=int(row[6]),
                )
                for row in rows
            )
        )
        # The cache keeps a failed scan too, so a project that hits the timeout doesn't wait for it on every entry.
        safe_cache_set(
            cache_key,
            {"calls": None if calls is None else [asdict(library) for library in calls]},
            HEALTH_QUERY_CACHE_SECONDS,
        )
        return calls

    def _health_query_cache_key(self, name: str, inputs: dict[str, Any]) -> str:
        # A cache hit skips the masking of the query, so the key needs the reader's property access from the payload.
        return self._cache_key_for({**self.get_cache_payload(), name: inputs})

    def _run_health_query(self, query_type: str, query: ast.SelectQuery) -> list[Any] | None:
        """The rows of a query that only explains a health finding. None when it fails, so that the finding keeps the
        wording without the explanation and the exposure answer doesn't fail."""
        try:
            with tags_context(experiment_query_surface="exposure_health", experiment_exposures_path="direct_scan"):
                response = execute_hogql_query(
                    query_type=query_type,
                    query=query,
                    team=self.team,
                    user=self.user,
                    timings=self.timings,
                    modifiers=self.modifiers,
                    # A profile that breaks on timeout returns partial counts, which would read as real ones.
                    settings=HogQLGlobalSettings(
                        max_execution_time=HEALTH_QUERY_TIMEOUT_SECONDS, timeout_overflow_mode="throw"
                    ),
                    # The exposure query runs both on a page load and in the background, and this query follows it.
                    workload=self.workload,
                )
        except ClickHouseQueryTimeOut:
            # The timeout above is the query's budget, so hitting it on a large project is expected, not an error.
            logger.warning("exposure_health_query_timed_out", experiment_id=self.experiment.id, query_type=query_type)
            return None
        except Exception as error:
            capture_exception(error)
            return None
        return response.results or []

    @staticmethod
    def _health_findings(health: ExperimentHealth) -> list[ExperimentExposureHealthFinding]:
        return [
            ExperimentExposureHealthFinding(
                code=ExperimentExposureHealthFindingCode(finding.code.value),
                subcode=finding.subcode,
                reason=finding.reason,
                severity=ExperimentExposureHealthFindingSeverity(finding.severity.value),
                title=finding.title,
                detail=finding.detail,
                evidence=dict(finding.evidence),
                actions=[ExperimentExposureHealthFindingActionKind(action.value) for action in finding.actions],
                diagnostic_ref=finding.diagnostic_ref,
                check=ExperimentExposureHealthCheckKey(finding.check.value) if finding.check else None,
            )
            for finding in health.findings
        ]

    @staticmethod
    def _health_checks(health: ExperimentHealth) -> list[ExperimentExposureHealthCheck]:
        return [
            ExperimentExposureHealthCheck(
                key=ExperimentExposureHealthCheckKey(check.key.value),
                name=check.name,
                description=check.description,
                status=ExperimentExposureHealthCheckStatus(check.status.value),
                reason=check.reason,
                values={key.value: value for key, value in check.values.items()},
                rule=ExperimentExposuresQueryRunner._health_check_rule(check.rule) if check.rule else None,
                as_of=check.as_of,
            )
            for check in health.checks
        ]

    @staticmethod
    def _health_check_rule(rule: ExperimentHealthCheckRule) -> ExperimentExposureHealthCheckRule:
        return ExperimentExposureHealthCheckRule(
            value=ExperimentExposureHealthValueKey(rule.value.value),
            threshold=rule.threshold,
            warns=ExperimentExposureHealthRuleSide(rule.warns.value),
            test=_RULE_TESTS[rule.test] if rule.test else None,
            minimum=ExperimentExposureHealthRuleMinimum(
                value=ExperimentExposureHealthValueKey(rule.minimum.value.value), threshold=rule.minimum.threshold
            )
            if rule.minimum
            else None,
        )

    def _exposure_criteria_dict(self) -> dict[str, Any] | None:
        return self.exposure_criteria.model_dump(mode="json") if self.exposure_criteria is not None else None

    def _validate_warehouse_native_exposure(self, user: Any) -> str:
        """The connection id, after the checks a save runs. The connection can be deleted after the save, and the
        user can lose access to it."""
        connection_id = validate_experiment_warehouse_native_sources(
            exposure_criteria=self._exposure_criteria_dict(), metrics=[], team=self.team, user=user
        )
        if connection_id is None:
            raise ValidationError("Warehouse-native sources need a connection_id.")
        return connection_id

    def _on_user_changed(self) -> None:
        super()._on_user_changed()
        if self.warehouse_native_exposure is not None:
            refuse_anonymous_warehouse_native_reader(self.user)

    def validate_query_runner_access(self, user: User) -> bool:
        # A cached result is shared by every user of the team, so the connection access check runs before
        # the cache lookup, not only when the statement runs.
        if self.warehouse_native_exposure is not None:
            validate_warehouse_native_sources_for_runner(
                exposure_criteria=self._exposure_criteria_dict(), metrics=[], team=self.team, user=user
            )
        return True

    def query_status_labels(self) -> list[str] | None:
        # Retrieving an async result skips validate_query_runner_access, so the status carries the connection
        # for the status endpoint to check.
        if self.warehouse_native_exposure is None or not self.warehouse_native_exposure.connection_id:
            return None
        return [f"{WAREHOUSE_NATIVE_QUERY_STATUS_LABEL_PREFIX}{self.warehouse_native_exposure.connection_id}"]

    def _run_in_warehouse(self, statement: str, connection_id: str) -> HogQLQueryResponse:
        return execute_hogql_query(
            query_type="ExperimentExposuresQuery",
            query=statement,
            team=self.team,
            user=self.user,
            bypass_warehouse_access_control=self.bypass_warehouse_access_control,
            send_raw_query=True,
            connection_id=connection_id,
            timings=self.timings,
            settings=HogQLGlobalSettings(max_execution_time=600),
        )

    def _evaluate_warehouse_native_exposures(
        self, multiple_variant_handling: MultipleVariantHandling
    ) -> list[ExposureDayCount]:
        """Runs the exposure query in the customer's warehouse. One row per day and variant comes back."""
        assert self.warehouse_native_exposure is not None
        connection_id = self._validate_warehouse_native_exposure(self.user)
        builder = WarehouseNativeQueryBuilder(
            exposure=self.warehouse_native_exposure,
            variants=tuple(self.variants),
            excluded_variants=tuple(sorted(self.excluded_variants)),
            date_from=self.date_range_query.date_from(),
            date_to=self.date_range_query.date_to(),
            multiple_variant_handling=multiple_variant_handling,
        )

        def run(statement: str) -> HogQLQueryResponse:
            try:
                return self._run_in_warehouse(statement, connection_id)
            except ExposedHogQLError as error:
                # The same class, so a timeout or an outage still classifies as one.
                raise type(error)(builder.explain_error(statement, str(error))) from error

        response = run(builder.build_exposures(self.team.timezone))
        # A second pass over the exposure query, so a wrong total comes with the rows it left out and why. The counts
        # only explain the totals, so a timeout or an outage on this statement leaves them unknown and keeps the totals.
        try:
            left_out = run(builder.build_exposure_rows_left_out())
        except ExposedHogQLError as error:
            # The type, not the message: BigQuery can put a row's contents into an error message.
            logger.warning(
                "warehouse_native_rows_left_out_failed",
                experiment_id=self.experiment.id,
                error_type=type(error).__name__,
            )
            self._rows_left_out = None
        else:
            self._rows_left_out = _exposure_rows_left_out(left_out.results or [])
        return [
            ExposureDayCount(
                # The BigQuery client returns a DATE column as a date. A response that went through JSON carries text.
                day=day if isinstance(day, date) else date.fromisoformat(str(day)[:10]),
                variant=str(variant),
                count=int(count),
            )
            for day, variant, count in response.results or []
        ]

    @experiment_error_handler
    def _calculate(self) -> ExperimentExposureQueryResponse:
        tag_queries(
            experiment_id=self.query.experiment_id,
            experiment_name=self.query.experiment_name,
            experiment_feature_flag_key=self.feature_flag_key,
            product=Product.EXPERIMENTS,
            experiment_query_surface="exposures_timeseries",
            experiment_metric_events_path="not_applicable",
            # Set before _get_exposure_query() runs the exposures precompute build, so that build
            # sub-query inherits this id via the tag context and can be grouped under this read.
            experiment_query_group_id=uuid.uuid4(),
        )

        exposure_params: ExposureQueryParams | None = None
        if self.warehouse_native_exposure is not None:
            multiple_variant_handling = get_multiple_variant_handling_from_experiment(self.exposure_criteria)
            exposed_by_library = None
            results = self._fill_date_gaps(
                [
                    (row.day, row.variant, row.count)
                    for row in self._evaluate_warehouse_native_exposures(multiple_variant_handling)
                ]
            )
        else:
            exposure_params = get_exposure_config_params_for_builder(self.exposure_criteria, self.experiment.start_date)
            multiple_variant_handling = exposure_params.multiple_variant_handling
            # Set limit to avoid being cut-off by the default 100 rows limit
            query = self._get_exposure_query(exposure_params)
            query.limit = ast.Constant(value=QUERY_ROW_LIMIT)

            response = execute_hogql_query(
                query_type="ExperimentExposuresQuery",
                query=query,
                team=self.team,
                user=self.user,
                timings=self.timings,
                modifiers=self.modifiers,
                settings=HogQLGlobalSettings(max_execution_time=600),
            )

            # The precomputed exposures carry no library, and with an activation the timeseries reads none.
            reads_library = self._precomputed_exposures is None and exposure_params.activation_config is None
            exposed_by_library = _exposed_by_library(response.results) if reads_library else None
            results = self._fill_date_gaps([row[:3] for row in response.results])
        variant_series: dict[str, ExperimentExposureTimeSeries] = {}

        variant_data: dict[str, dict[str, int]] = {}
        daily_exposures: dict[str, dict[date, int]] = {}
        for result in results:
            day, variant, count = result
            if variant not in variant_data:
                variant_data[variant] = {}
            variant_data[variant][day.isoformat()] = count
            daily_exposures.setdefault(variant, {})[day] = int(count)

        for variant, daily_counts in variant_data.items():
            sorted_days = sorted(daily_counts.keys())
            cumulative_counts = []
            running_total = 0

            for day in sorted_days:
                running_total += daily_counts[day]
                cumulative_counts.append(int(running_total))

            variant_series[variant] = ExperimentExposureTimeSeries(
                variant=variant, days=sorted_days, exposure_counts=cumulative_counts
            )

        # Keep the configured variant order, with MULTIPLE_VARIANT_KEY last
        ordered_timeseries = []
        for variant in self.variants:
            if variant in variant_series:
                ordered_timeseries.append(variant_series[variant])

        if MULTIPLE_VARIANT_KEY in variant_series:
            ordered_timeseries.append(variant_series[MULTIPLE_VARIANT_KEY])

        total_exposures = {}
        for variant, series in variant_series.items():
            total_exposures[variant] = int(series.exposure_counts[-1]) if series.exposure_counts else 0

        sample_ratio_mismatch = self._calculate_srm(total_exposures)
        bias_risk = self._evaluate_bias_risk(total_exposures, multiple_variant_handling)
        exposures = ExposureTotals(
            total_exposures=total_exposures,
            multiple_variant_handling=multiple_variant_handling,
            sample_ratio_mismatch_p_value=sample_ratio_mismatch.p_value if sample_ratio_mismatch else None,
            sample_ratio_expected=sample_ratio_mismatch.expected if sample_ratio_mismatch else {},
            daily_exposures=daily_exposures,
            hours_since_launch=self.experiment.hours_since_launch(read_activity_log=self._can_read_flag_history()),
            counts_groups=aggregates_by_group(self.group_type_index),
            filters_test_accounts=applies_test_account_filters(self.team, self.exposure_criteria),
            has_positive_test_account_filter=has_positive_test_account_filter(self.team),
            reads_precomputed_exposures=self._precomputed_exposures is not None,
            rows_left_out=self._rows_left_out,
            data_until=self._exposures_data_until(),
        )
        if exposure_params is None:
            health = self._evaluate_warehouse_native_health(exposures)
        else:
            health = self._evaluate_health(exposures, exposure_params)

        return ExperimentExposureQueryResponse(
            timeseries=ordered_timeseries,
            total_exposures=total_exposures,
            date_range=self.date_range,
            sample_ratio_mismatch=sample_ratio_mismatch,
            bias_risk=bias_risk,
            health_findings=self._health_findings(health),
            health_checks=self._health_checks(health),
            exposed_by_library=exposed_by_library,
            rows_left_out=self._rows_left_out,
        )

    def to_query(self) -> ast.SelectQuery:
        raise ValueError("Cannot convert exposure query to raw query")

    def _fill_date_gaps(self, results):
        """
        Fills in every date of the analysis range for every configured variant, including a
        variant with zero exposures in the whole window. The response then carries an empty
        timeseries (all counts 0) for that variant instead of omitting it.
        """
        date_range = self._get_date_range()

        # A draft experiment has no start date, so it has no exposures.
        if not date_range.date_from:
            return []

        start_date = datetime.fromisoformat(date_range.date_from).date()
        end_date = datetime.fromisoformat(date_range.date_to).date() if date_range.date_to else datetime.now().date()

        result_dict = {}
        variants = set(self.variants)
        for day, variant, count in results:
            result_dict[(day, variant)] = count
            variants.add(variant)

        complete_results = []
        current_date = start_date
        while current_date <= end_date:
            for variant in variants:
                count = result_dict.get((current_date, variant), 0)
                complete_results.append((current_date, variant, count))
            current_date += timedelta(days=1)

        return complete_results

    def get_cache_payload(self) -> dict:
        payload = super().get_cache_payload()
        payload["experiment_exposures_response_version"] = 6
        # The sample ratio finding can name a split change from the flag's history, so a reader who can't read the
        # history, a userless run included, must not get a cached answer of one who can.
        if not self._can_read_flag_history():
            payload["flag_history_hidden"] = True
        # The test account filter finding asks the user to edit these filters, so an edit must not serve the old answer.
        if applies_test_account_filters(self.team, self.exposure_criteria):
            payload["test_account_filters"] = self.team.test_account_filters
        # The billing limit checks read the limits when the answer is computed, so a limit that starts, moves or lifts
        # must not serve the answer computed before it.
        limits = self._billing_limits
        if limits is not None and limits.events_ends_at is not None:
            payload["events_billing_limit_ends_at"] = limits.events_ends_at.isoformat()
        if limits is not None and limits.feature_flags_ends_at is not None:
            payload["feature_flags_billing_limit_ends_at"] = limits.feature_flags_ends_at.isoformat()
        return payload


# The exposure schema types a single choice as a literal rather than an enum.
_RULE_TESTS: dict[ExperimentHealthRuleTest, Literal["chi_squared"]] = {
    ExperimentHealthRuleTest.CHI_SQUARED: "chi_squared"
}


def _exposure_rows_left_out(rows: list[Any]) -> ExperimentWarehouseNativeRowsLeftOut:
    """The rows of the diagnostic statement: one per reason, and one per value for an unknown variant. The statement
    caps the values, so every row also carries the total of its reason."""
    unknown_variants: dict[str, int] = {}
    unknown_variant_rows = 0
    empty_id = 0
    for reason, value, count, reason_count in rows:
        if reason == "unknown_variant":
            unknown_variants[str(value)] = unknown_variants.get(str(value), 0) + int(count)
            unknown_variant_rows = int(reason_count)
        elif reason == "empty_id":
            empty_id += int(count)
    return ExperimentWarehouseNativeRowsLeftOut(
        unknown_variants=unknown_variants, unknown_variant_rows=unknown_variant_rows, empty_id=empty_id
    )


def _exposed_by_library(rows: list[Any]) -> dict[str, int]:
    """Sums the `exposed_by_library` column of the timeseries rows over the days and the variants."""
    exposed: dict[str, int] = {}
    for *_, (libraries, counts) in rows:
        for library, count in zip(libraries, counts):
            exposed[library] = exposed.get(library, 0) + int(count)
    return exposed
