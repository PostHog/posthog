import re
from datetime import UTC, datetime, timedelta
from functools import cached_property

from posthog.schema import (
    ExperimentMeanMetric,
    ExperimentRatioMetric,
    ExperimentWarehouseNativeExposureConfig,
    ExperimentWarehouseNativeMathType,
    ExperimentWarehouseNativeNode,
    MultipleVariantHandling,
)

from posthog.hogql.direct_sql.bigquery_adapter import ensure_read_only_raw_bigquery_statement
from posthog.hogql.direct_sql.raw_sql import nestable_direct_statement
from posthog.hogql.errors import ExposedHogQLError, InternalHogQLError

from posthog.dataclasses import frozen

from products.experiments.backend.hogql_queries import MULTIPLE_VARIANT_KEY
from products.experiments.backend.hogql_queries.experiment_metric_values import get_conversion_window_seconds

# The value column goes into the statement as an identifier. BigQuery escapes a quoted identifier
# with backslashes, so a plain name is the only form that needs no escaping at all.
_PLAIN_COLUMN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A BigQuery error names a line and a column of the statement it ran, as "at [8:20]".
_STATEMENT_POSITION = re.compile(r"at \[(\d+):(\d+)\]")
# The BigQuery client appends the error's reason, location and message to the message, so the message reads twice.
_CLIENT_ERROR_DETAILS = re.compile(r";\s*reason: .*$", re.DOTALL)


@frozen
class _EmbeddedQuery:
    """A customer's query as it sits in a statement: the label the errors call it by, and its first and last line."""

    label: str
    first_line: int
    last_line: int


def _source_cte(name: str, query: str, label: str) -> str:
    try:
        # The builder applies the read-only check itself, so that the check does not depend on the
        # code that runs the statement.
        statement = nestable_direct_statement(ensure_read_only_raw_bigquery_statement(query), dialect="bigquery")
    except ExposedHogQLError as error:
        raise ExposedHogQLError(f"The {label} cannot run. {error}") from error
    # The customer's query goes in without indentation, because indentation would change a string
    # that spans several lines.
    return f"{name} AS (\n{statement}\n)"


def _string_literal(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
    return f"'{escaped}'"


def _timestamp_literal(value: datetime) -> str:
    return f"TIMESTAMP '{value.astimezone(UTC).isoformat(sep=' ')}'"


class WarehouseNativeQueryBuilder:
    """Builds the BigQuery statement that calculates one metric of a warehouse-native experiment.

    The statement runs in the customer's warehouse. It returns one row per variant, with the column
    names of the ClickHouse metric queries, so the same code can read both results. The customer's
    queries go in unchanged as CTEs. This class adds the join between the exposures and the metric
    rows, and the aggregation.

    Every CTE name starts with a prefix that no query of the customer contains, and every column
    reference names its CTE, so that no name of the customer's queries can change what a reference
    means.

    Only one CTE reads each CTE. BigQuery runs a CTE again for each reference to it, so a second
    reader would run the customer's query a second time.
    """

    def __init__(
        self,
        *,
        exposure: ExperimentWarehouseNativeExposureConfig,
        variants: tuple[str, ...],
        date_from: datetime,
        date_to: datetime,
        multiple_variant_handling: MultipleVariantHandling,
        metric: ExperimentMeanMetric | ExperimentRatioMetric | None = None,
        excluded_variants: tuple[str, ...] = (),
    ):
        """Without a metric the builder can only build the exposures statement. `excluded_variants` are the variants
        of the flag that the experiment leaves out on purpose: their rows don't count, and they aren't unknown."""
        self.exposure = exposure
        self.metric = metric
        self.variants = variants
        self.excluded_variants = excluded_variants
        self.date_from = date_from
        self.date_to = date_to
        self.multiple_variant_handling = multiple_variant_handling
        self.conversion_window_seconds = get_conversion_window_seconds(metric) if metric is not None else 0

    @cached_property
    def _sources(self) -> dict[str, ExperimentWarehouseNativeNode]:
        candidates: dict[str, object]
        if self.metric is None:
            return {}
        if isinstance(self.metric, ExperimentRatioMetric):
            candidates = {"numerator": self.metric.numerator, "denominator": self.metric.denominator}
        else:
            candidates = {"metric": self.metric.source}
        sources: dict[str, ExperimentWarehouseNativeNode] = {}
        for name, candidate in candidates.items():
            if not isinstance(candidate, ExperimentWarehouseNativeNode):
                raise ExposedHogQLError("A warehouse-native experiment can only calculate warehouse-native metrics.")
            sources[name] = candidate
        return sources

    @cached_property
    def _prefix(self) -> str:
        """The start of every CTE name.

        A CTE hides a table of the same name from every CTE after it. A customer's query that reads
        a table named like a CTE of this statement would read the CTE and not the table.
        """
        # BigQuery compares CTE names without regard to case.
        customer_text = "\n".join([self.exposure.query, *(source.query for source in self._sources.values())]).lower()
        prefix = "posthog_"
        attempt = 1
        while prefix in customer_text:
            attempt += 1
            prefix = f"posthog_{attempt}_"
        return prefix

    def _refuse_unsupported_options(self) -> None:
        """A statement that ignored one of these options would return a result that the user did not ask for."""
        assert self.metric is not None
        if isinstance(self.metric, ExperimentRatioMetric):
            winsorized = any(
                bounds is not None
                and (bounds.lower_bound_percentile is not None or bounds.upper_bound_percentile is not None)
                for bounds in (self.metric.numerator_outlier_handling, self.metric.denominator_outlier_handling)
            )
        else:
            winsorized = (
                self.metric.lower_bound_percentile is not None or self.metric.upper_bound_percentile is not None
            )
        if winsorized:
            raise ExposedHogQLError("Warehouse-native metrics do not support outlier handling yet.")
        if self.metric.breakdownFilter is not None and self.metric.breakdownFilter.breakdowns:
            raise ExposedHogQLError("Warehouse-native metrics do not support breakdowns yet.")

    def _row_value(self, source: ExperimentWarehouseNativeNode, source_cte: str) -> str:
        if source.math != ExperimentWarehouseNativeMathType.SUM:
            return "1.0"
        if not source.math_property:
            raise ExposedHogQLError("A warehouse-native metric that sums values needs a value column.")
        if not _PLAIN_COLUMN_NAME.fullmatch(source.math_property):
            raise ExposedHogQLError(
                "The value column of a warehouse-native metric can only contain letters, numbers and underscores. "
                "Rename the column in the metric query."
            )
        return f"CAST({source_cte}.`{source.math_property}` AS FLOAT64)"

    def _exposure_row_ctes(self) -> list[str]:
        """The customer's exposure query, and its rows cast to the columns the statements read."""
        source = f"{self._prefix}exposure_source"
        rows = f"{self._prefix}exposure_rows"
        return [
            _source_cte(source, self.exposure.query, "exposure query"),
            f"""{rows} AS (
    SELECT
        CAST({source}.entity_id AS STRING) AS entity_id,
        CAST({source}.variant AS STRING) AS variant,
        CAST({source}.`timestamp` AS TIMESTAMP) AS exposure_time
    FROM {source}
)""",
        ]

    def _exposure_ctes(self) -> list[str]:
        """One row per entity: its variant and the time of its first exposure in the experiment's date range."""
        rows = f"{self._prefix}exposure_rows"
        if self.multiple_variant_handling == MultipleVariantHandling.FIRST_SEEN:
            variant = f"MIN_BY({rows}.variant, {rows}.exposure_time)"
        else:
            variant = (
                f"IF(COUNT(DISTINCT {rows}.variant) > 1, {_string_literal(MULTIPLE_VARIANT_KEY)}, MIN({rows}.variant))"
            )
        variants = ", ".join(_string_literal(variant_key) for variant_key in self.variants)
        return [
            *self._exposure_row_ctes(),
            f"""{self._prefix}exposures AS (
    SELECT
        {rows}.entity_id AS entity_id,
        {variant} AS variant,
        MIN({rows}.exposure_time) AS first_exposure_time
    FROM {rows}
    WHERE {rows}.exposure_time >= {_timestamp_literal(self.date_from)}
        AND {rows}.exposure_time <= {_timestamp_literal(self.date_to)}
        AND {rows}.variant IN ({variants})
        AND {rows}.entity_id IS NOT NULL
        AND TRIM({rows}.entity_id) != ''
    GROUP BY {rows}.entity_id
)""",
        ]

    def _source_rows_ctes(self, name: str) -> list[str]:
        """The rows of one metric source that are in the time range of the experiment."""
        source = self._sources[name]
        source_cte = f"{self._prefix}{name}_source"
        event_time = f"CAST({source_cte}.`timestamp` AS TIMESTAMP)"
        # With a conversion window, the window of a late exposure can end after the experiment.
        last_event_time = self.date_to + timedelta(seconds=self.conversion_window_seconds)
        return [
            _source_cte(source_cte, source.query, f"{name} query"),
            f"""{self._prefix}{name}_rows AS (
    SELECT
        CAST({source_cte}.entity_id AS STRING) AS entity_id,
        {event_time} AS event_time,
        {self._row_value(source, source_cte)} AS value
    FROM {source_cte}
    WHERE {event_time} >= {_timestamp_literal(self.date_from)}
        AND {event_time} < {_timestamp_literal(last_event_time)}
)""",
        ]

    def _entity_metrics_cte(self, rows: str, value_columns: tuple[str, ...]) -> str:
        """One row per exposed entity: its variant, and for each value column the sum of the rows that count.

        A row counts from the first exposure of its entity. With a conversion window it counts until
        the window ends.
        """
        exposures = f"{self._prefix}exposures"
        window_end = ""
        if self.conversion_window_seconds > 0:
            window_end = (
                f"\n        AND {rows}.event_time < TIMESTAMP_ADD({exposures}.first_exposure_time, "
                f"INTERVAL {self.conversion_window_seconds} SECOND)"
            )
        sums = "".join(f",\n        COALESCE(SUM({rows}.{column}), 0) AS {column}" for column in value_columns)
        return f"""{self._prefix}entity_metrics AS (
    SELECT
        {exposures}.entity_id AS entity_id,
        {exposures}.variant AS variant,
        COUNT({rows}.entity_id) > 0 AS has_rows{sums}
    FROM {exposures}
    LEFT JOIN {rows}
        ON {rows}.entity_id = {exposures}.entity_id
        AND {rows}.event_time >= {exposures}.first_exposure_time{window_end}
    GROUP BY {exposures}.entity_id, {exposures}.variant
)"""

    def _build_mean_query(self) -> str:
        assert isinstance(self.metric, ExperimentMeanMetric)
        entity_metrics = f"{self._prefix}entity_metrics"
        ctes = [
            *self._exposure_ctes(),
            *self._source_rows_ctes("metric"),
            self._entity_metrics_cte(f"{self._prefix}metric_rows", ("value",)),
        ]
        value = f"{entity_metrics}.value"
        if self.metric.threshold is not None:
            # A threshold turns the value of each entity into 1 or 0, and 1 and 0 equal their own squares.
            value = f"IF({value} >= {float(self.metric.threshold)!r}, 1, 0)"
        return f"""WITH {",\n".join(ctes)}
SELECT
    {entity_metrics}.variant AS variant,
    COUNT({entity_metrics}.entity_id) AS num_users,
    SUM({value}) AS total_sum,
    SUM({value} * {value}) AS total_sum_of_squares,
    COUNTIF({entity_metrics}.has_rows) AS entities_with_rows
FROM {entity_metrics}
GROUP BY {entity_metrics}.variant"""

    def _build_ratio_query(self) -> str:
        numerator_rows = f"{self._prefix}numerator_rows"
        denominator_rows = f"{self._prefix}denominator_rows"
        metric_rows = f"{self._prefix}metric_rows"
        entity_metrics = f"{self._prefix}entity_metrics"
        ctes = [
            *self._exposure_ctes(),
            *self._source_rows_ctes("numerator"),
            *self._source_rows_ctes("denominator"),
            # The rows of both sources go into one CTE, so that one join can read the exposures.
            f"""{metric_rows} AS (
    SELECT
        {numerator_rows}.entity_id AS entity_id,
        {numerator_rows}.event_time AS event_time,
        {numerator_rows}.value AS numerator_value,
        0.0 AS denominator_value
    FROM {numerator_rows}
    UNION ALL
    SELECT
        {denominator_rows}.entity_id AS entity_id,
        {denominator_rows}.event_time AS event_time,
        0.0 AS numerator_value,
        {denominator_rows}.value AS denominator_value
    FROM {denominator_rows}
)""",
            self._entity_metrics_cte(metric_rows, ("numerator_value", "denominator_value")),
        ]
        numerator = f"{entity_metrics}.numerator_value"
        denominator = f"{entity_metrics}.denominator_value"
        return f"""WITH {",\n".join(ctes)}
SELECT
    {entity_metrics}.variant AS variant,
    COUNT({entity_metrics}.entity_id) AS num_users,
    SUM({numerator}) AS total_sum,
    SUM({numerator} * {numerator}) AS total_sum_of_squares,
    SUM({denominator}) AS denominator_sum,
    SUM({denominator} * {denominator}) AS denominator_sum_squares,
    SUM({numerator} * {denominator}) AS numerator_denominator_sum_product,
    COUNTIF({entity_metrics}.has_rows) AS entities_with_rows
FROM {entity_metrics}
GROUP BY {entity_metrics}.variant"""

    def build_exposures(self, timezone: str) -> str:
        """One row per day and variant: how many entities were first exposed that day. The day is in the
        team's timezone, which is how the results page counts days."""
        exposures = f"{self._prefix}exposures"
        return f"""WITH {",\n".join(self._exposure_ctes())}
SELECT
    DATE({exposures}.first_exposure_time, {_string_literal(timezone)}) AS day,
    {exposures}.variant AS variant,
    COUNT({exposures}.entity_id) AS exposures
FROM {exposures}
GROUP BY 1, 2
ORDER BY 1, 2"""

    def build_exposure_rows_left_out(self) -> str:
        """The exposure rows in the experiment's window that it leaves out, counted by reason. A row whose variant
        the flag does not serve is counted by the value seen, so the user can spot a misspelt variant. The window
        bounds the scan as it does for the exposures statement, so a table with years of history is not read in
        full. The customer's query runs once: every reason comes from one pass over its rows, and the cap on the
        values is applied after. Each row also carries the total of its reason, so the capped values don't hide how
        many rows the reason left out."""
        rows = f"{self._prefix}exposure_rows"
        left_out = f"{self._prefix}left_out"
        counts = f"{self._prefix}left_out_counts"
        # The cap applies to the unknown variant values only, so a flood of them cannot push out another reason.
        max_unknown = 50
        known = ", ".join(_string_literal(variant_key) for variant_key in (*self.variants, *self.excluded_variants))
        unknown_variant = f"({rows}.variant IS NULL OR {rows}.variant NOT IN ({known}))"
        return f"""WITH {",\n".join(self._exposure_row_ctes())},
{left_out} AS (
    SELECT
        CASE
            WHEN {rows}.entity_id IS NULL OR TRIM({rows}.entity_id) = '' THEN 'empty_id'
            WHEN {unknown_variant} THEN 'unknown_variant'
        END AS reason,
        COALESCE({rows}.variant, '') AS variant
    FROM {rows}
    WHERE {rows}.exposure_time >= {_timestamp_literal(self.date_from)}
        AND {rows}.exposure_time <= {_timestamp_literal(self.date_to)}
),
{counts} AS (
    SELECT
        {left_out}.reason AS reason,
        IF({left_out}.reason = 'unknown_variant', {left_out}.variant, NULL) AS value,
        COUNT(*) AS row_count
    FROM {left_out}
    WHERE {left_out}.reason IS NOT NULL
    GROUP BY 1, 2
)
SELECT
    {counts}.reason AS reason,
    {counts}.value AS value,
    {counts}.row_count AS row_count,
    SUM({counts}.row_count) OVER (PARTITION BY {counts}.reason) AS reason_row_count
FROM {counts}
QUALIFY {counts}.reason != 'unknown_variant'
    OR ROW_NUMBER() OVER (PARTITION BY {counts}.reason ORDER BY {counts}.row_count DESC) <= {max_unknown}
ORDER BY 3 DESC"""

    def explain_error(self, statement: str, message: str) -> str:
        """The message of a BigQuery error on `statement`, worded for the person who wrote the queries in it. The
        position in the message points into the statement, which they never see, so it becomes a position in their
        query, or its end. A position outside their queries says so, because then the statement itself is wrong."""
        message = _CLIENT_ERROR_DETAILS.sub("", message).strip()
        queries = self._embedded_queries(statement)

        def in_customer_query(match: re.Match[str]) -> str:
            line, column = int(match.group(1)), int(match.group(2))
            for query in queries:
                if query.first_line <= line <= query.last_line:
                    # A customer's query starts on its own line, without indentation, so the column holds.
                    return f"at [{line - query.first_line + 1}:{column}] of the {query.label}"
                if line == query.last_line + 1:
                    # A query that stops short, such as one that ends in WHERE, fails on the line that closes it.
                    return f"at the end of the {query.label}"
            return f"{match.group(0)} of the statement PostHog built around your queries"

        return _STATEMENT_POSITION.sub(in_customer_query, message)

    def _embedded_queries(self, statement: str) -> list[_EmbeddedQuery]:
        """Where each customer query sits in the statement, by the label the errors use."""
        queries = [("exposure query", f"{self._prefix}exposure_source", self.exposure.query)]
        queries.extend(
            (f"{name} query", f"{self._prefix}{name}_source", source.query) for name, source in self._sources.items()
        )
        embedded_queries: list[_EmbeddedQuery] = []
        for label, cte, query in queries:
            # The whole CTE, because one query can start like another and would then be found inside it.
            start = statement.find(_source_cte(cte, query, label))
            if start < 0:
                continue
            embedded = nestable_direct_statement(ensure_read_only_raw_bigquery_statement(query), dialect="bigquery")
            first_line = statement.count("\n", 0, start) + 2
            embedded_queries.append(
                _EmbeddedQuery(label=label, first_line=first_line, last_line=first_line + embedded.count("\n"))
            )
        return embedded_queries

    def build(self) -> str:
        if self.metric is None:
            raise InternalHogQLError("The metric statement needs a metric.")
        self._refuse_unsupported_options()
        if isinstance(self.metric, ExperimentRatioMetric):
            return self._build_ratio_query()
        return self._build_mean_query()
