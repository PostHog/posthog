from dataclasses import replace
from datetime import date
from enum import StrEnum
from typing import cast

from posthog.schema import Breakdown, ExperimentEventExposureConfig, MultipleBreakdownType, MultipleVariantHandling

from posthog.hogql import ast
from posthog.hogql.parser import parse_expr, parse_select
from posthog.hogql.property import apply_path_cleaning, property_to_expr

from posthog.hogql_queries.utils.breakdowns import BREAKDOWN_NULL_STRING_LABEL, BREAKDOWN_OTHER_STRING_LABEL

from products.experiments.backend.hogql_queries import MULTIPLE_VARIANT_KEY
from products.experiments.backend.hogql_queries.base_query_utils import event_or_action_to_filter
from products.experiments.backend.hogql_queries.breakdown_injector import BreakdownInjector
from products.experiments.backend.hogql_queries.experiment_query_context import ExperimentQueryContext, MaturityGate
from products.experiments.backend.hogql_queries.exposure_query_logic import (
    DEFAULT_EXPOSURE_EVENT,
    EXPERIMENT_EXPOSURE_EVENT,
    PERSON_ENTITY_KEY,
    RULE_ID_PROPERTY,
    RULE_VARIANT_KEY_PROPERTY,
    exposure_event_name_filter,
)
from products.growth.backend.facade.sdks import sdk_library_names


class ExposureSegmentDimension(StrEnum):
    # pinned: the `srm` finding names its evidence keys and its reasons after these values.
    LIBRARY = "library"
    LIBRARY_VERSION = "library_version"
    PAGE = "page"
    SCREEN = "screen"


# `segments_query` reads them as the columns breakdown_value_1 to breakdown_value_4, in this order.
_SEGMENT_BREAKDOWNS = (
    Breakdown(property="$lib", type=MultipleBreakdownType.EVENT),
    Breakdown(property="$lib_version", type=MultipleBreakdownType.EVENT),
    Breakdown(property="$pathname", type=MultipleBreakdownType.EVENT),
    Breakdown(property="$screen_name", type=MultipleBreakdownType.EVENT),
)


def _optimize_and_chain(expr: ast.Expr) -> ast.Expr:
    """
    Drops True constants from an AND chain. The SQL templates use True as a no-op filter, and
    removing it preserves ClickHouse index optimizations.
    """
    if not isinstance(expr, ast.And):
        return expr

    filtered = [e for e in expr.exprs if not (isinstance(e, ast.Constant) and e.value is True)]

    if len(filtered) == 0:
        return ast.Constant(value=True)
    elif len(filtered) == 1:
        return filtered[0]
    else:
        return ast.And(exprs=filtered)


class ExposureQueryBuilder:
    """
    Builds exposure queries shared across aggregate results, the exposures tab,
    precomputation, and actors queries.

    The exposure SELECT query (``select_query``/``_build_exposure_select_query``
    and its precomputed equivalent ``_build_exposure_from_precomputed``) returns
    one row per entity with the following output columns:

    - ``entity_id``: the experiment entity (person or group)
    - ``variant``: the attributed variant for the entity
    - ``first_exposure_time``: timestamp of the entity's first exposure
    - ``last_exposure_time``: timestamp of the entity's last exposure
    - ``exposure_event_uuid``: uuid of the first exposure event
    - ``exposure_session_id``: session id of the first exposure event
    - optional breakdown columns (one per configured breakdown), attributed from
      the entity's first exposure via ``argMin``

    The builder takes the experiment-level invariants via ``ExperimentQueryContext``
    plus the narrow inputs that depend on the current metric/precomputation state:
    the optional ``breakdown_injector``, the ``maturity`` gate of the current build
    with the metric's ``maturity_window_seconds`` (the window starts at the entity's
    first exposure), and the optional ``preaggregation_job_ids`` used to read from
    the precomputed exposures table instead of scanning events.
    """

    def __init__(
        self,
        context: ExperimentQueryContext,
        breakdown_injector: BreakdownInjector | None = None,
        maturity: MaturityGate | None = None,
        maturity_window_seconds: int = 0,
        preaggregation_job_ids: list[str] | None = None,
    ):
        self.context = context
        self.breakdown_injector = breakdown_injector
        self.maturity = maturity
        self.maturity_window_seconds = maturity_window_seconds
        self.preaggregation_job_ids = preaggregation_job_ids

    def _maturity_having(self, first_exposure_time: ast.Expr) -> ast.Expr | None:
        if self.maturity is None:
            return None
        return self.maturity.condition(first_exposure_time, self.maturity_window_seconds)

    def timeseries_query(self, with_library: bool = False) -> ast.SelectQuery:
        """Daily exposure counts per variant. Each entity counts once, on its first exposure day.

        With `with_library` and without an activation, the `exposed_by_library` column counts the entities of each row
        by the SDK library (`$lib`) of their first exposure, as a (libraries, counts) pair of arrays. A library outside
        PostHog's own SDKs counts under BREAKDOWN_OTHER_STRING_LABEL, and a missing one under
        BREAKDOWN_NULL_STRING_LABEL.
        """
        with_library = with_library and self.context.activation_config is None
        query = parse_select(
            """
            WITH first_exposures AS ({first_exposures_select})

            SELECT
                first_exposures.day AS day,
                first_exposures.variant AS variant,
                count(first_exposures.entity_id) AS exposed_count
            FROM first_exposures
            WHERE notEmpty(variant)
            GROUP BY first_exposures.day, first_exposures.variant
            ORDER BY first_exposures.day ASC
            """,
            placeholders={
                "first_exposures_select": self._build_first_exposures_day_select(with_library=with_library),
            },
        )

        assert isinstance(query, ast.SelectQuery)
        if with_library:
            # The library is a column of the same scan, so it costs no second read of the events.
            query.select.append(
                ast.Alias(
                    alias="exposed_by_library",
                    expr=parse_expr("sumMap([first_exposures.library], [1])"),
                )
            )
        return query

    def segments_query(self, top_values: int, first_exposed_after: date | None = None) -> ast.SelectQuery:
        """
        Persons or groups by variant and by the SDK library of their first exposure, by the version of that library,
        and by the page of the exposure, or by its screen when it has no path. The team's path cleaning rules group
        the pages. Columns: dimension, library, segment, variant, exposed_count. `library` holds the library of a
        version segment, and is empty in the other dimensions. In each dimension, the `top_values` segments with the
        most persons or groups keep their own rows, and the others share the BREAKDOWN_OTHER_STRING_LABEL segment, so
        that one path per URL can't grow the result. With `first_exposed_after`, only the persons or groups first
        exposed after that day in the team's timezone count, as in the daily counts of timeseries_query.
        """
        entities = ExposureQueryBuilder(
            context=replace(self.context, breakdowns=_SEGMENT_BREAKDOWNS),
            breakdown_injector=BreakdownInjector(list(_SEGMENT_BREAKDOWNS)),
        ).select_query()
        # The window functions rank the segments on the grouped rows, so the events are scanned once.
        query = parse_select(
            """
            SELECT dimension, library, segment, variant, sum(exposed_count) AS exposed_count
            FROM (
                SELECT
                    dimension,
                    if(segment_rank <= {top_values}, segment_library, '') AS library,
                    if(segment_rank <= {top_values}, segment_value, {other_segments}) AS segment,
                    variant,
                    exposed_count
                FROM (
                    SELECT
                        dimension,
                        segment_library,
                        segment_value,
                        variant,
                        exposed_count,
                        dense_rank() OVER (
                            PARTITION BY dimension ORDER BY segment_total DESC, segment_library ASC, segment_value ASC
                        ) AS segment_rank
                    FROM (
                        SELECT
                            dimension,
                            segment_library,
                            segment_value,
                            variant,
                            exposed_count,
                            sum(exposed_count) OVER (
                                PARTITION BY dimension, segment_library, segment_value
                            ) AS segment_total
                        FROM (
                            SELECT
                                segment_tuple.1 AS dimension,
                                segment_tuple.2 AS segment_library,
                                segment_tuple.3 AS segment_value,
                                variant,
                                count() AS exposed_count
                            FROM ({entities}) AS entities
                            ARRAY JOIN arrayConcat(
                                [
                                    ({library}, '', breakdown_value_1),
                                    ({library_version}, breakdown_value_1, breakdown_value_2)
                                ],
                                multiIf(
                                    notEmpty(breakdown_value_3) AND breakdown_value_3 != {no_value},
                                    [({page}, '', {page_value})],
                                    notEmpty(breakdown_value_4) AND breakdown_value_4 != {no_value},
                                    [({screen}, '', breakdown_value_4)],
                                    []
                                )
                            ) AS segment_tuple
                            WHERE notEmpty(variant) AND {first_exposed}
                            GROUP BY dimension, segment_library, segment_value, variant
                        )
                    )
                )
            )
            GROUP BY dimension, library, segment, variant
            """,
            placeholders={
                "entities": entities,
                "top_values": ast.Constant(value=top_values),
                "other_segments": ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL),
                "no_value": ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                "library": ast.Constant(value=ExposureSegmentDimension.LIBRARY.value),
                "library_version": ast.Constant(value=ExposureSegmentDimension.LIBRARY_VERSION.value),
                "page": ast.Constant(value=ExposureSegmentDimension.PAGE.value),
                "page_value": apply_path_cleaning(ast.Field(chain=["breakdown_value_3"]), self.context.team),
                "screen": ast.Constant(value=ExposureSegmentDimension.SCREEN.value),
                "first_exposed": (
                    parse_expr(
                        "toDate(toString(first_exposure_time)) > {day}",
                        placeholders={"day": ast.Constant(value=first_exposed_after)},
                    )
                    if first_exposed_after is not None
                    else ast.Constant(value=True)
                ),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        # HogQL adds LIMIT 100 otherwise. The variants and the `$multiple` variant times the segments of each dimension.
        query.limit = ast.Constant(
            value=(len(self.context.variants) + 1) * (top_values + 1) * len(ExposureSegmentDimension)
        )
        return query

    def exposed_count_query(self) -> ast.SelectQuery:
        """The persons or groups exposed, in one row. Each counts once, as in timeseries_query."""
        query = parse_select(
            """
            SELECT count() AS exposed_count
            FROM ({first_exposures_select}) AS first_exposures
            WHERE notEmpty(first_exposures.variant)
            """,
            placeholders={"first_exposures_select": self._build_first_exposures_day_select()},
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def _build_first_exposures_day_select(self, with_library: bool = False) -> ast.SelectQuery:
        """Per-entity (entity_id, variant, day-of-first-exposure) select feeding the timeseries. `with_library` adds the
        library of the first exposure, as segments_query reads it, and applies only without an activation."""
        if self.context.activation_config is not None:
            query = parse_select(
                """
                SELECT
                    {entity_key} AS entity_id,
                    any(flag_exposures.variant) AS variant,
                    toDate(toString(min(timestamp))) AS day
                FROM events
                INNER JOIN ({flag_exposures}) AS flag_exposures
                    ON {entity_key} = flag_exposures.entity_id
                WHERE {activation_predicate}
                    AND timestamp >= flag_exposures.first_flag_exposure_time
                GROUP BY entity_id
                """,
                placeholders={
                    "entity_key": parse_expr(self.context.entity_key),
                    "flag_exposures": self._build_flag_exposures_subquery(),
                    "activation_predicate": self.build_activation_predicate(),
                },
            )
        else:
            query = parse_select(
                """
                SELECT
                    {entity_key} AS entity_id,
                    {variant_expr} AS variant,
                    toDate(toString(min(timestamp))) AS day
                FROM events
                WHERE {exposure_predicate}
                GROUP BY entity_id
                """,
                placeholders={
                    "entity_key": parse_expr(self.context.entity_key),
                    "variant_expr": self.build_variant_expr_for_mean(),
                    "exposure_predicate": self.build_exposure_predicate(),
                },
            )
        assert isinstance(query, ast.SelectQuery)
        if with_library and self.context.activation_config is None:
            [(_, library_expr)] = BreakdownInjector(
                [Breakdown(property="$lib", type=MultipleBreakdownType.EVENT)]
            ).build_breakdown_exprs()
            # Any sender can set `$lib`, so the column keeps only the names of PostHog's own SDKs. That bounds the
            # distinct values before any grouping, however many values the events carry.
            query.select.append(
                ast.Alias(
                    alias="library",
                    expr=parse_expr(
                        "argMin(multiIf({library} IN {sdk_libraries}, {library}, {library} = {no_library}, {library}, {other_library}), timestamp)",
                        placeholders={
                            "library": library_expr,
                            "sdk_libraries": ast.Tuple(
                                exprs=[ast.Constant(value=name) for name in sdk_library_names()]
                            ),
                            "no_library": ast.Constant(value=BREAKDOWN_NULL_STRING_LABEL),
                            "other_library": ast.Constant(value=BREAKDOWN_OTHER_STRING_LABEL),
                        },
                    ),
                )
            )
        return query

    def _build_precomputed_entity_id_expr(self) -> ast.Expr:
        return parse_expr(self.context.precomputed_entity_id_sql())

    def _build_precomputed_variant_expr(self) -> ast.Expr:
        if self.context.multiple_variant_handling == MultipleVariantHandling.FIRST_SEEN:
            return parse_expr("argMin(t.variant, t.first_exposure_time)")
        return parse_expr(
            "if(uniqExact(t.variant) > 1, {multiple_key}, argMin(t.variant, t.first_exposure_time))",
            placeholders={"multiple_key": ast.Constant(value=MULTIPLE_VARIANT_KEY)},
        )

    def daily_exposures_from_precomputed(self, job_ids: list[str]) -> ast.SelectQuery:
        """Same output as timeseries_query, read from the precomputed exposures table."""
        entity_id_expr = self._build_precomputed_entity_id_expr()
        variant_expr = self._build_precomputed_variant_expr()

        query = parse_select(
            """
            WITH deduplicated AS (
                SELECT
                    {entity_id_expr} AS entity_id,
                    {variant_expr} AS variant,
                    min(t.first_exposure_time) AS first_exposure_time
                FROM experiment_exposures_preaggregated AS t
                WHERE t.job_id IN {job_ids}
                    AND t.team_id = {team_id}
                    AND t.first_exposure_time >= {date_from}
                    AND t.first_exposure_time <= {date_to}
                GROUP BY entity_id
            )
            SELECT
                toDate(toString(first_exposure_time)) AS day,
                variant AS variant,
                count(entity_id) AS exposed_count
            FROM deduplicated
            WHERE notEmpty(variant)
            GROUP BY day, variant
            ORDER BY day ASC
            """,
            placeholders={
                "entity_id_expr": entity_id_expr,
                "variant_expr": variant_expr,
                "job_ids": ast.Constant(value=job_ids),
                "team_id": ast.Constant(value=self.context.team.id),
                "date_from": self.context.date_range_query.date_from_as_hogql(),
                "date_to": self.context.date_range_query.date_to_as_hogql(),
            },
        )

        assert isinstance(query, ast.SelectQuery)
        return query

    def build_test_accounts_filter(self) -> ast.Expr:
        if (
            self.context.filter_test_accounts
            and isinstance(self.context.team.test_account_filters, list)
            and len(self.context.team.test_account_filters) > 0
        ):
            return ast.And(
                exprs=[
                    property_to_expr(property, self.context.team) for property in self.context.team.test_account_filters
                ]
            )
        return ast.Constant(value=True)

    def build_variant_property(self) -> ast.Field:
        # A rule's variants can return equal values, so only the variant key tells its arms apart.
        if self.context.feature_flag_rule_id is not None:
            return ast.Field(chain=["properties", RULE_VARIANT_KEY_PROPERTY])

        # $feature_flag_called carries the variant in $feature_flag_response. $experiment_exposure
        # is an ingestion-side duplicate of $feature_flag_called with the same properties.
        if isinstance(
            self.context.exposure_config, ExperimentEventExposureConfig
        ) and self.context.exposure_config.event in (DEFAULT_EXPOSURE_EVENT, EXPERIMENT_EXPOSURE_EVENT):
            return ast.Field(chain=["properties", "$feature_flag_response"])

        return ast.Field(chain=["properties", f"$feature/{self.context.feature_flag_key}"])

    def build_exposure_event_predicate(self) -> ast.Expr:
        """Event-level exposure predicate, without date, variant, or test-account conditions."""
        if self.context.feature_flag_rule_id is not None:
            return self._build_rule_exposure_event_predicate(self.context.feature_flag_rule_id)

        exposure_config = self.context.exposure_config
        if not (
            isinstance(exposure_config, ExperimentEventExposureConfig)
            and exposure_config.event in (DEFAULT_EXPOSURE_EVENT, EXPERIMENT_EXPOSURE_EVENT)
        ):
            return event_or_action_to_filter(self.context.team, exposure_config)

        event_predicate = exposure_event_name_filter(
            exposure_config.event, read_copies=self.context.read_exposure_copies
        )
        if exposure_config.properties:
            event_predicate = ast.And(
                exprs=[
                    event_predicate,
                    ast.And(exprs=[property_to_expr(prop, self.context.team) for prop in exposure_config.properties]),
                ]
            )

        # $feature_flag_called and $experiment_exposure are not specific to one flag, so without the
        # flag key filter, exposures of other experiments would count too.
        return ast.And(
            exprs=[
                event_predicate,
                parse_expr(
                    "{flag_property} = {feature_flag_key}",
                    placeholders={
                        "flag_property": ast.Field(chain=["properties", "$feature_flag"]),
                        "feature_flag_key": ast.Constant(value=self.context.feature_flag_key),
                    },
                ),
            ]
        )

    def _build_rule_exposure_event_predicate(self, rule_id: str) -> ast.Expr:
        """
        The exposures of a rule-linked experiment: the $experiment_exposure events that an SDK sends for
        this rule. A rule ID belongs to one experiment, so the events of the flag's other rules do not
        count, and neither does a $feature_flag_called event or an ingestion copy of one, which never
        carries a rule ID on $experiment_exposure. The flag key stays in the predicate because its
        property is the one a materialized column serves. The property filters of the exposure criteria
        narrow these events as they narrow the default exposure of a legacy experiment.
        """
        predicate = parse_expr(
            "event = {event} AND {flag_property} = {feature_flag_key} AND {rule_property} = {rule_id}",
            placeholders={
                "event": ast.Constant(value=EXPERIMENT_EXPOSURE_EVENT),
                "flag_property": ast.Field(chain=["properties", "$feature_flag"]),
                "feature_flag_key": ast.Constant(value=self.context.feature_flag_key),
                "rule_property": ast.Field(chain=["properties", RULE_ID_PROPERTY]),
                "rule_id": ast.Constant(value=rule_id),
            },
        )
        exposure_config = self.context.exposure_config
        if isinstance(exposure_config, ExperimentEventExposureConfig) and exposure_config.properties:
            property_filters = [property_to_expr(prop, self.context.team) for prop in exposure_config.properties]
            return ast.And(exprs=[predicate, *property_filters])
        return predicate

    def build_entity_key_filter(self) -> ast.Expr:
        """
        For group experiments, excludes exposure events that don't carry the group key.
        SDKs emit these when the flag is evaluated before a group is set; without this
        filter they all collapse into a single entity with entity_id = '', which can
        absorb a large share of the traffic under one variant. Funnels apply the same
        rule to aggregation_target when aggregating by group.
        """
        if self.context.entity_key == PERSON_ENTITY_KEY:
            return ast.Constant(value=True)
        return ast.Call(name="notEmpty", args=[ast.Field(chain=[self.context.entity_key])])

    def build_exposure_predicate(self) -> ast.Expr:
        return _optimize_and_chain(
            parse_expr(
                """
                timestamp >= {date_from}
                AND timestamp <= {date_to}
                AND {event_predicate}
                AND {test_accounts_filter}
                AND {variant_property} IN {variants}
                AND {entity_key_filter}
                """,
                placeholders={
                    "date_from": self.context.date_range_query.date_from_as_hogql(),
                    "date_to": self.context.date_range_query.date_to_as_hogql(),
                    "event_predicate": self.build_exposure_event_predicate(),
                    "variant_property": self.build_variant_property(),
                    "variants": ast.Constant(value=list(self.context.variants)),
                    "test_accounts_filter": self.build_test_accounts_filter(),
                    "entity_key_filter": self.build_entity_key_filter(),
                },
            )
        )

    def build_exposure_step_predicate(self) -> ast.Expr:
        """
        Row-level predicate for rows that can serve as the funnel's exposure step (step_0).
        In activation mode that is the activation event; qualification (at/after the first
        flag exposure) is enforced by the exposures-CTE temporal filter, which activation
        mode forces on for funnels.
        """
        if self.context.activation_config is not None:
            return self.build_activation_predicate()
        return self.build_exposure_predicate()

    def build_exposure_step_event_predicate(self) -> ast.Expr:
        """
        Event-level variant of build_exposure_step_predicate (no date, variant, or
        test-account conditions), for callers that apply those separately.
        """
        if self.context.activation_config is not None:
            return event_or_action_to_filter(self.context.team, self.context.activation_config)
        return self.build_exposure_event_predicate()

    def reads_precomputed(self) -> bool:
        """
        Whether select_query() reads the precomputed exposures table. Job ids alone do not
        decide it: activation mode and breakdowns scan events even when job ids are set.
        """
        # Activation mode never reads precomputed exposures: the per-day cache is built from
        # the flag predicate alone and cannot express the cross-day flag→activation ordering.
        if self.context.activation_config is not None:
            return False
        return bool(self.preaggregation_job_ids) and not self.context.breakdowns

    def select_query(self) -> ast.SelectQuery:
        if self.context.activation_config is not None:
            return self._build_activation_exposure_select_query()

        if self.reads_precomputed():
            assert self.preaggregation_job_ids is not None
            return self.precomputed_select_query(self.preaggregation_job_ids)

        return self._build_exposure_select_query()

    def exposure_identifier_expr(self, events_join_key: str) -> ast.Expr:
        """
        The value of `events_join_key` for each entity, as a column of select_query(), for a join to a data
        warehouse table.

        argMin takes the join key from the first exposure, so each entity_id gets one identifier. Do not add the
        join key to GROUP BY: a user with exposures that carry different join key values would then fan out into
        several rows.

        The precomputed table stores no join key. A person_id join key needs none, because the scan groups by that
        same person_id, so the first exposure's person_id is always the entity_id.
        """
        if self.reads_precomputed():
            if events_join_key != PERSON_ENTITY_KEY or self.context.entity_key != PERSON_ENTITY_KEY:
                raise ValueError(f"Precomputed exposures cannot supply the '{events_join_key}' join key")
            return ast.Field(chain=["entity_id"])
        return ast.Call(
            name="argMin",
            args=[ast.Field(chain=cast(list[str | int], events_join_key.split("."))), ast.Field(chain=["timestamp"])],
        )

    def _build_flag_exposures_subquery(self) -> ast.SelectQuery:
        """
        Per-entity flag exposures feeding activation mode: variant assignment (with
        multiple-variant handling) and the first default exposure time an activation
        event must follow.
        """
        query = parse_select(
            """
                SELECT
                    {entity_key} AS entity_id,
                    {variant_expr} AS variant,
                    min(timestamp) AS first_flag_exposure_time
                FROM events
                WHERE {exposure_predicate}
                GROUP BY entity_id
            """,
            placeholders={
                "entity_key": parse_expr(self.context.entity_key),
                "variant_expr": self.build_variant_expr_for_mean(),
                "exposure_predicate": self.build_exposure_predicate(),
            },
        )
        assert isinstance(query, ast.SelectQuery)
        return query

    def build_activation_predicate(self) -> ast.Expr:
        """
        Row predicate for activation events: date range, event/action + property filters, and
        test-account exclusion. No variant filter: activation events don't carry flag
        properties; the variant comes from the flag-exposure rows this joins against.
        """
        assert self.context.activation_config is not None
        return _optimize_and_chain(
            parse_expr(
                """
                timestamp >= {date_from}
                AND timestamp <= {date_to}
                AND {event_predicate}
                AND {test_accounts_filter}
                """,
                placeholders={
                    "date_from": self.context.date_range_query.date_from_as_hogql(),
                    "date_to": self.context.date_range_query.date_to_as_hogql(),
                    "event_predicate": event_or_action_to_filter(self.context.team, self.context.activation_config),
                    "test_accounts_filter": self.build_test_accounts_filter(),
                },
            )
        )

    def _build_activation_exposure_select_query(self) -> ast.SelectQuery:
        """
        Activation-mode exposure select: same output shape as _build_exposure_select_query,
        but an entity only qualifies via an activation event at/after its first flag exposure,
        and first/last exposure times, event uuid, and session id come from activation events.
        """
        exposure_query = parse_select(
            """
                SELECT
                    {entity_key} AS entity_id,
                    any(flag_exposures.variant) AS variant,
                    min(timestamp) AS first_exposure_time,
                    max(timestamp) AS last_exposure_time,
                    argMin(uuid, timestamp) AS exposure_event_uuid,
                    argMin(`$session_id`, timestamp) AS exposure_session_id
                    -- _finalize_exposure_select appends the breakdown columns
                FROM events
                INNER JOIN ({flag_exposures}) AS flag_exposures
                    ON {entity_key} = flag_exposures.entity_id
                WHERE {activation_predicate}
                    AND timestamp >= flag_exposures.first_flag_exposure_time
                GROUP BY entity_id
            """,
            placeholders={
                "entity_key": parse_expr(self.context.entity_key),
                "flag_exposures": self._build_flag_exposures_subquery(),
                "activation_predicate": self.build_activation_predicate(),
            },
        )
        assert isinstance(exposure_query, ast.SelectQuery)
        return self._finalize_exposure_select(exposure_query)

    def _build_exposure_select_query(self) -> ast.SelectQuery:
        exposure_query = parse_select(
            """
                SELECT
                    {entity_key} AS entity_id,
                    {variant_expr} AS variant,
                    min(timestamp) AS first_exposure_time,
                    max(timestamp) AS last_exposure_time,
                    argMin(uuid, timestamp) AS exposure_event_uuid,
                    argMin(`$session_id`, timestamp) AS exposure_session_id
                    -- _finalize_exposure_select appends the breakdown columns
                FROM events
                WHERE {exposure_predicate}
                GROUP BY entity_id
            """,
            placeholders={
                "entity_key": parse_expr(self.context.entity_key),
                "variant_expr": self.build_variant_expr_for_mean(),
                "exposure_predicate": self.build_exposure_predicate(),
            },
        )
        assert isinstance(exposure_query, ast.SelectQuery)
        return self._finalize_exposure_select(exposure_query)

    def _finalize_exposure_select(self, exposure_query: ast.SelectQuery) -> ast.SelectQuery:
        if self.breakdown_injector:
            breakdown_exprs = self.breakdown_injector.build_breakdown_exprs(table_alias="")

            # argMin attributes each entity to the breakdown value of its first exposure. An entity
            # whose exposures carry different values is then counted in one breakdown only.
            for alias, expr in breakdown_exprs:
                breakdown_attributed = parse_expr("argMin({expr}, timestamp)", placeholders={"expr": expr})
                exposure_query.select.append(ast.Alias(alias=alias, expr=breakdown_attributed))

        # Filter out users whose conversion window hasn't elapsed yet
        maturity_having = self._maturity_having(parse_expr("min(timestamp)"))
        if maturity_having is not None:
            if exposure_query.having is None:
                exposure_query.having = maturity_having
            else:
                exposure_query.having = ast.And(exprs=[exposure_query.having, maturity_having])

        return exposure_query

    def precomputed_select_query(self, job_ids: list[str]) -> ast.SelectQuery:
        """
        Builds the exposure CTE from the lazy-computed table instead of scanning events. Returns
        the same column shape as _build_exposure_select_query().

        Re-aggregates across jobs, because the same user can appear in several time-window jobs.
        A job can cover a wider time range than the experiment (so that it can be reused), so the
        query also filters on the experiment start and end dates.
        """
        # The lazy-computed table stores entity_id as String, but person_id is UUID in events.
        # Cast back to match the type expected by downstream JOINs.
        entity_id_expr = self._build_precomputed_entity_id_expr()
        variant_expr = self._build_precomputed_variant_expr()

        query = parse_select(
            """
                SELECT
                    {entity_id_expr} AS entity_id,
                    {variant_expr} AS variant,
                    min(t.first_exposure_time) AS first_exposure_time,
                    max(t.last_exposure_time) AS last_exposure_time,
                    argMin(t.exposure_event_uuid, t.first_exposure_time) AS exposure_event_uuid,
                    argMin(t.exposure_session_id, t.first_exposure_time) AS exposure_session_id
                FROM experiment_exposures_preaggregated AS t
                WHERE t.job_id IN {job_ids}
                    AND t.team_id = {team_id}
                    AND t.first_exposure_time >= {date_from}
                    AND t.first_exposure_time <= {date_to}
                GROUP BY entity_id
            """,
            placeholders={
                "entity_id_expr": entity_id_expr,
                "variant_expr": variant_expr,
                "job_ids": ast.Constant(value=job_ids),
                "team_id": ast.Constant(value=self.context.team.id),
                "date_from": self.context.date_range_query.date_from_as_hogql(),
                "date_to": self.context.date_range_query.date_to_as_hogql(),
            },
        )
        assert isinstance(query, ast.SelectQuery)

        # Filter out users whose conversion window hasn't elapsed yet, anchored on
        # first exposure
        maturity_having = self._maturity_having(parse_expr("min(t.first_exposure_time)"))
        if maturity_having is not None:
            if query.having is None:
                query.having = maturity_having
            else:
                query.having = ast.And(exprs=[query.having, maturity_having])

        return query

    def precomputation_query(self) -> tuple[str, dict[str, ast.Expr]]:
        """
        Returns (query_string, placeholders) for lazy computation.

        The lazy computation system fills the {time_window_min} and {time_window_max}
        placeholders for each daily bucket. Pass the returned placeholders to ensure_precomputed().
        """
        if self.context.activation_config is not None:
            # Callers gate on has_activation_config before precomputing; a cache built from
            # this per-day query would count flag exposures alone and poison later reads.
            raise ValueError("Activation-mode exposures cannot be precomputed per day")

        # Keep in sync with _build_exposure_select_query. This query uses < for time_window_max
        # (exclusive end for bucket boundaries), where the normal query uses <= (inclusive end for
        # the experiment boundary).
        #
        # The time_window_min/max placeholders define the job's cache window
        # (UTC-day-aligned). The experiment_date_from/to placeholders tighten
        # the scan to the actual experiment dates so that variant aggregation
        # only considers events within the experiment.
        query_string = (
            """
            SELECT
                {entity_key} AS entity_id,
                {variant_expr} AS variant,
                min(timestamp) AS first_exposure_time,
                max(timestamp) AS last_exposure_time,
                argMin(uuid, timestamp) AS exposure_event_uuid,
                argMin(`$session_id`, timestamp) AS exposure_session_id,
                [] AS breakdown_value"""
            + self.context.precompute_distinct_id_column_sql("argMin(distinct_id, timestamp)")
            + """
            FROM events
            WHERE timestamp >= {time_window_min}
                AND timestamp < {time_window_max}
                AND timestamp >= {experiment_date_from}
                AND timestamp <= {experiment_date_to}
                AND {event_predicate}
                AND {test_accounts_filter}
                AND {variant_property} IN {variants}
            GROUP BY entity_id
        """
        )

        placeholders = {
            "entity_key": parse_expr(self.context.entity_key),
            "variant_expr": self.build_variant_expr_for_mean(),
            "event_predicate": self.build_exposure_event_predicate(),
            "test_accounts_filter": self.build_test_accounts_filter(),
            "variant_property": self.build_variant_property(),
            "variants": ast.Constant(value=list(self.context.variants)),
            "experiment_date_from": self.context.date_range_query.date_from_as_hogql(),
            "experiment_date_to": self.context.date_range_query.date_to_as_hogql(),
        }

        return query_string, placeholders

    def build_variant_expr_for_mean(self) -> ast.Expr:
        """
        Per-entity variant: the first-seen variant under FIRST_SEEN handling. Otherwise
        MULTIPLE_VARIANT_KEY when the entity saw more than one variant.
        """
        if self.context.multiple_variant_handling == MultipleVariantHandling.FIRST_SEEN:
            return parse_expr(
                "argMin({variant_property}, timestamp)",
                placeholders={
                    "variant_property": self.build_variant_property(),
                },
            )
        else:
            return parse_expr(
                "if(uniqExact({variant_property}) > 1, {multiple_key}, any({variant_property}))",
                placeholders={
                    "variant_property": self.build_variant_property(),
                    "multiple_key": ast.Constant(value=MULTIPLE_VARIANT_KEY),
                },
            )
