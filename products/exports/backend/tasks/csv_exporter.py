import os
import re
import csv
import json
import datetime
import tempfile
import textwrap
from collections import OrderedDict
from collections.abc import Generator, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn, Optional, Protocol
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

from django.conf import settings
from django.http import QueryDict

import requests
import structlog
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ValidationError
from requests.exceptions import HTTPError
from rest_framework.utils.encoders import JSONEncoder
from rest_framework_csv.renderers import CSVRenderer

from posthog.schema import FunnelVizType, NodeKind, QuerySchemaRoot, StepOrderValue

from posthog.hogql.constants import CSV_EXPORT_BREAKDOWN_LIMIT_INITIAL, CSV_EXPORT_BREAKDOWN_LIMIT_LOW, CSV_EXPORT_LIMIT
from posthog.hogql.errors import TableAccessDeniedError
from posthog.hogql.query import LimitContext

from posthog.api.services.query import process_query_dict
from posthog.event_usage import AnalyticsProps, EventSource
from posthog.exceptions import ClickHouseQuerySizeExceeded
from posthog.exceptions_capture import capture_exception
from posthog.hogql_queries.query_runner import ExecutionMode
from posthog.hogql_queries.utils.breakdowns import (
    BREAKDOWN_NULL_DISPLAY,
    BREAKDOWN_NULL_STRING_LABEL,
    BREAKDOWN_OTHER_DISPLAY,
    BREAKDOWN_OTHER_STRING_LABEL,
)
from posthog.hogql_queries.utils.result_series import (
    get_action_names,
    get_result_series,
    get_series_custom_name,
    get_series_key,
)
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.query_creator_access import creator_access_revoked, report_creator_access_revoked
from posthog.schema_migrations.upgrade import upgrade
from posthog.security.spreadsheet_safety import sanitize_formula_injection
from posthog.tasks.exporter import EXPORT_TIMER
from posthog.utils import absolute_uri

from products.exports.backend.models.exported_asset import ExportedAsset, save_content_from_file

from .failure_handler import ExcelColumnLimitExceeded, is_reportable_export_failure

logger = structlog.get_logger(__name__)

RESULT_LIMIT_KEYS = ("distinct_ids",)
RESULT_LIMIT_LENGTH = 10
QUERY_PAGE_SIZE = 10000


def sanitize_value_for_excel(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    return ILLEGAL_CHARACTERS_RE.sub("", value)


class TabularWriter(Protocol):
    def write_header(self, columns: list[str]) -> None: ...
    def write_row(self, row: dict) -> None: ...
    def finish(self) -> str: ...  # returns path to temp file


class CsvWriter(TabularWriter):
    def __init__(self, headers: dict[str, list[str]] | None = None) -> None:
        # One query field can appear several times under different display labels.
        self._headers = {key: iter(labels) for key, labels in (headers or {}).items()}
        self._tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="")
        self._writer: csv.DictWriter | None = None

    def write_header(self, columns: list[str]) -> None:
        self._writer = csv.DictWriter(self._tmp, fieldnames=columns, extrasaction="ignore")
        # Write sanitized header manually — fieldnames must stay raw for dict key lookup
        labels = (next(self._headers[c], c) if c in self._headers else c for c in columns)
        self._writer.writer.writerow([sanitize_formula_injection(label) for label in labels])

    def write_row(self, row: dict) -> None:
        assert self._writer is not None
        self._writer.writerow({k: sanitize_formula_injection(v) for k, v in row.items()})

    def finish(self) -> str:
        self._tmp.close()
        return self._tmp.name


class ExcelWriter(TabularWriter):
    def __init__(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False)
        self._path = self._tmp.name
        self._tmp.close()  # openpyxl manages file writing
        self._workbook = Workbook(write_only=True)
        self._worksheet = self._workbook.create_sheet()
        self._columns: list[str] = []
        self._column_widths: list[int] = []
        self._row_count = 0
        self._alignment = Alignment(wrap_text=True, vertical="top")
        self._header_font = Font(bold=True)
        self._header_fill = PatternFill(fill_type="solid", fgColor="EDEDED")

    def _append_row(self, values: list[str | int | float | bool | None], *, header: bool = False) -> None:
        cells = []
        line_count = 1
        max_lines = 27
        for value, width in zip(values, self._column_widths):
            cell = WriteOnlyCell(self._worksheet, value=value)
            cell.alignment = self._alignment
            if header:
                cell.font = self._header_font
                cell.fill = self._header_fill
            cells.append(cell)
            if isinstance(value, str) and line_count < max_lines:
                if len(value) > width * max_lines:
                    line_count = max_lines
                else:
                    line_count = min(
                        max_lines,
                        max(
                            line_count,
                            sum(max(1, len(textwrap.wrap(line, width=width - 2))) for line in value.splitlines()),
                        ),
                    )
        self._row_count += 1
        self._worksheet.row_dimensions[self._row_count].height = min(409, 15 * line_count + 6)
        self._worksheet.append(cells)
        del self._worksheet.row_dimensions[self._row_count]

    def write_header(self, columns: list[str]) -> None:
        self._columns = columns
        try:
            self._column_widths = [min(60, max(28, len(c) + 2)) for c in columns]
            self._worksheet.freeze_panes = "A2"
            for index, width in enumerate(self._column_widths, start=1):
                self._worksheet.column_dimensions[get_column_letter(index)].width = width
            self._append_row([sanitize_formula_injection(sanitize_value_for_excel(c)) for c in columns], header=True)
        except ValueError as e:
            if "Invalid column index" in str(e):
                raise ExcelColumnLimitExceeded() from e
            raise

    def write_row(self, row: dict) -> None:
        values = []
        for col in self._columns:
            value = row.get(col)
            if value is not None and not isinstance(value, str | int | float | bool):
                value = str(value)
            # Strip illegal Excel chars first so formula check sees the final string
            value = sanitize_value_for_excel(value)
            value = sanitize_formula_injection(value)
            values.append(value)
        try:
            self._append_row(values)
        except ValueError as e:
            if "Invalid column index" in str(e):
                raise ExcelColumnLimitExceeded() from e
            raise

    def finish(self) -> str:
        if self._columns:
            self._worksheet.auto_filter.ref = f"A1:{get_column_letter(len(self._columns))}{self._row_count}"
        self._workbook.save(self._path)
        return self._path


@dataclass
class RowBuffer:
    file: Any
    columns: list[str]
    seen_keys: set[str]
    row_count: int

    def __iter__(self) -> Iterator[dict]:
        for line in self.file:
            if line.strip():
                yield json.loads(line)


@contextmanager
def _buffer_rows(
    exported_asset: ExportedAsset, limit: int, analytics_props: Optional[AnalyticsProps] = None
) -> Iterator[RowBuffer]:
    """Buffer rows to a temp file, discovering columns along the way.

    Yields a RowBuffer that exposes:
    - columns: list of column names (grouped by prefix)
    - seen_keys: set of all seen keys
    - row_count: number of rows
    - __iter__: yields rows as dicts
    """
    with tempfile.NamedTemporaryFile(mode="w+", suffix=".jsonl", delete=True) as jsonl_file:
        row_count, columns, seen_keys = _write_rows_to_jsonl(
            jsonl_file, exported_asset, limit, analytics_props=analytics_props
        )
        jsonl_file.seek(0)

        yield RowBuffer(
            file=jsonl_file,
            columns=columns,
            seen_keys=seen_keys,
            row_count=row_count,
        )


def _group_columns_by_prefix(all_keys: list[str]) -> list[str]:
    """Group columns by their top-level prefix.

    Ensures all 'properties.*' columns are grouped together, all 'distinct_ids.*'
    columns are together, etc. Maintains insertion order within each group.
    """
    ordered_fields: OrderedDict[str, list[str]] = OrderedDict()
    for key in all_keys:
        prefix = key.split(".")[0]
        if prefix in ordered_fields:
            ordered_fields[prefix].append(key)
        else:
            ordered_fields[prefix] = [key]

    return [key for group in ordered_fields.values() for key in group]


def add_query_params(url: str, params: dict[str, str]) -> str:
    """
    Uses parse_qsl because parse_qs turns all values into lists but doesn't unbox them when re-encoded
    """
    parsed = urlparse(url)
    query_params = parse_qsl(parsed.query, keep_blank_values=True)

    update_params: list[tuple[str, Any]] = []
    for param, value in query_params:
        if param in params:
            update_params.append((param, params.pop(param)))
        else:
            update_params.append((param, value))

    for key, value in params.items():
        update_params.append((key, value))

    encodedQueryParams = urlencode(update_params, quote_via=quote)
    parsed = parsed._replace(query=encodedQueryParams)
    return urlunparse(parsed)


def _get_breakdown_info(
    item: dict, breakdown_filter: Optional[dict]
) -> tuple[list[str | int | None], list[dict], bool]:
    """Extract breakdown info from query results.

    Supports both breakdown formats from BreakdownFilter (posthog/schema.py)
    """
    breakdown_values: list[str | int | None] = []
    breakdowns: list[dict] = []

    if "breakdown_value" in item:
        breakdown_value = item.get("breakdown_value")
        breakdown_values = breakdown_value if isinstance(breakdown_value, list) else [breakdown_value]

        breakdowns = breakdown_filter.get("breakdowns", []) if breakdown_filter else []
        # Fallback to simplified breakdown field if breakdowns array not present
        if not breakdowns and breakdown_filter and "breakdown" in breakdown_filter:
            breakdowns = [{"property": breakdown_filter.get("breakdown")}]

    has_breakdown_columns = bool(breakdowns)

    return breakdown_values, breakdowns, has_breakdown_columns


def _format_breakdown_value(breakdown_value: Any) -> str:
    """Format breakdown_value for CSV export in a type safe way."""
    if breakdown_value is None:
        return ""

    return "::".join(breakdown_value)


def _custom_name_column(
    query: Mapping[str, Any], node: Mapping[str, Any], action_names: Optional[Mapping[int, str | None]]
) -> str | None:
    # Each runner names a rename by its own rule: trends counts a `name` other than the series key, stickiness and
    # lifecycle count only `custom_name`, and the calendar heatmap reports no rename.
    if query.get("kind") == "TrendsQuery":
        if (query.get("trendsFilter") or {}).get("display") == "CalendarHeatmap":
            return None
        return get_series_custom_name(node, action_names)
    custom_name = node.get("custom_name")
    return custom_name if isinstance(custom_name, str) and custom_name else None


def _returns_funnel_steps(series_query: Optional[Mapping[str, Any]]) -> bool:
    # Steps and flow funnels return one row per step. A trends funnel returns conversion over time instead.
    if not series_query or series_query.get("kind") != NodeKind.FUNNELS_QUERY:
        return False
    viz_type = (series_query.get("funnelsFilter") or {}).get("funnelVizType")
    return viz_type in (None, FunnelVizType.STEPS, FunnelVizType.FLOW)


def _funnel_step_series(series_query: Optional[Mapping[str, Any]], step_index: int) -> Optional[Mapping[str, Any]]:
    if not series_query or series_query.get("kind") != NodeKind.FUNNELS_QUERY:
        return None
    # An unordered funnel's step N counts people who completed any N of the series, so no single series matches it.
    if (series_query.get("funnelsFilter") or {}).get("funnelOrderType") == StepOrderValue.UNORDERED:
        return None
    series = series_query.get("series")
    if not isinstance(series, list) or not 0 <= step_index < len(series):
        return None
    node = series[step_index]
    return node if isinstance(node, Mapping) else None


def _funnel_step_action_id(node: Optional[Mapping[str, Any]]) -> str | int | None:
    if node is None:
        return None
    kind = node.get("kind")
    if kind == NodeKind.EVENTS_NODE:
        return node.get("event")
    if kind == NodeKind.ACTIONS_NODE:
        return node.get("id")
    if kind == NodeKind.FUNNELS_DATA_WAREHOUSE_NODE:
        return node.get("table_name")
    return None


def _is_all_events_series(node: Optional[Mapping[str, Any]]) -> bool:
    return node is not None and node.get("kind") == NodeKind.EVENTS_NODE and node.get("event") is None


def _funnel_step_rows(
    steps: list[Mapping[str, Any]], series_query: Optional[Mapping[str, Any]]
) -> Iterator[dict[str, Any]]:
    for position, step in enumerate(steps):
        # A comparison funnel lists both periods in one list, and `order` restarts at 0 for each period.
        order = step.get("order")
        node = _funnel_step_series(series_query, order if isinstance(order, int) else position)
        name = step.get("custom_name") or step.get("name")
        action_id = _funnel_step_action_id(node)
        yield {
            "name": name or ("All events" if _is_all_events_series(node) else ""),
            "breakdown_value": _format_breakdown_value(step.get("breakdown_value")),
            "action_id": "" if action_id is None else action_id,
            "count": step.get("count", ""),
            "median_conversion_time (seconds)": step.get("median_conversion_time", ""),
            "average_conversion_time (seconds)": step.get("average_conversion_time", ""),
        }


def _series_query(query: dict) -> dict:
    # The runner unwraps a visualization node and runs the upgraded query, which stamps `kind` on legacy series nodes.
    upgraded = upgrade(deepcopy(query))
    source = upgraded.get("source")
    return source if upgraded.get("kind") == "InsightVizNode" and isinstance(source, dict) else upgraded


def _convert_response_to_csv_data(
    data: Any,
    breakdown_filter: Optional[dict] = None,
    series_query: Optional[Mapping[str, Any]] = None,
    action_names: Optional[Mapping[int, str | None]] = None,
) -> Generator[Any]:
    if isinstance(data.get("results"), list):
        results = data.get("results")
        if len(results) > 0 and (isinstance(results[0], list) or isinstance(results[0], tuple)) and data.get("types"):
            # e.g. {'columns': ['count()'], 'hasMore': False, 'results': [[1775]], 'types': ['UInt64']}
            # or {'columns': ['count()', 'event'], 'hasMore': False, 'results': [[551, '$feature_flag_called'], [265, '$autocapture']], 'types': ['UInt64', 'String']}
            for row in results:
                row_dict = {}
                for idx, x in enumerate(row):
                    if isinstance(x, dict):
                        for key in filter(
                            lambda y: y in RESULT_LIMIT_KEYS and len(x[y]) > RESULT_LIMIT_LENGTH, x.keys()
                        ):
                            total = len(x[key])
                            x[key] = x[key][:RESULT_LIMIT_LENGTH]
                            row_dict[f"{key}.total"] = f"Note: {total} {key} in total"

                    if not data.get("columns"):
                        row_dict[f"column_{idx}"] = x
                    else:
                        row_dict[data["columns"][idx]] = x
                yield row_dict
            return

    if isinstance(data.get("results"), list) or isinstance(data.get("results"), dict):
        results = data.get("results")
    elif isinstance(data.get("result"), list) or isinstance(data.get("result"), dict):
        results = data.get("result")
    else:
        return None

    if isinstance(results, list):
        first_result = next(iter(results), None)

        if not first_result:
            return
        elif len(results) == 1 and isinstance(first_result, dict) and set(first_result.keys()) == {"people", "count"}:
            # persons modal like
            yield from results[0].get("people")
            return
        elif isinstance(first_result, list) or _returns_funnel_steps(series_query):
            multiple_items = results if isinstance(first_result, list) else [results]
            # FUNNELS LIKE
            for items in multiple_items:
                yield from _funnel_step_rows(items, series_query)
            return
        elif first_result.get("appearances") and first_result.get("person"):
            # RETENTION PERSONS LIKE
            period = data["filters"]["period"] or "Day"
            for item in results:
                line = {"person": item["person"]["name"]}
                for index, data in enumerate(item["appearances"]):
                    line[f"{period} {index}"] = data

                yield line
            return
        elif first_result.get("values") and first_result.get("label"):
            # RETENTION LIKE
            for item in results:
                item_values = item.get("values", [])
                cohort_size = item_values[0]["count"] if item_values else 0

                if item.get("date"):
                    # Dated means we create a grid
                    line = {
                        "cohort": item["date"],
                        "cohort size": cohort_size,
                    }
                    for data in item_values:
                        line[data["label"]] = data["count"]
                else:
                    # Otherwise we just specify "Period" for titles
                    line = {
                        "cohort": item["label"],
                        "cohort size": cohort_size,
                    }
                    for index, data in enumerate(item_values):
                        line[f"Period {index}"] = data["count"]

                yield line
            return
        elif isinstance(first_result.get("data"), list) or (
            first_result.get("data") is None and "aggregated_value" in first_result
        ):
            is_comparison = first_result.get("compare_label")

            # take date labels from current results, when comparing against previous
            # as previous results will be indexed with offset
            date_labels_item = next((x for x in results if x.get("compare_label") == "current"), None)

            # TRENDS LIKE
            for index, item in enumerate(results):
                label = item.get("label", f"Series #{index + 1}")
                compare_label = item.get("compare_label", "")
                node = get_result_series(series_query, item) if series_query else None

                breakdown_values, breakdowns, has_breakdown_columns = _get_breakdown_info(item, breakdown_filter)

                if has_breakdown_columns and node is not None:
                    # The breakdown columns carry the value, so the series takes the runner's series label without it.
                    series_name = get_series_key(node, action_names) or "All events"
                else:
                    series_name = label

                if compare_label:
                    series_name = f"{series_name} - {compare_label}"

                line = {"series": series_name}

                label_item = date_labels_item if is_comparison else item

                custom_name = (
                    _custom_name_column(series_query, node, action_names) if series_query and node is not None else None
                )
                if custom_name:
                    line["custom name"] = custom_name

                for idx, val in enumerate(breakdown_values):
                    prop_name = breakdowns[idx].get("property") if idx < len(breakdowns) else None
                    if not prop_name:
                        continue
                    # Convert list property names to string (e.g., HogQL expressions)
                    if isinstance(prop_name, list):
                        prop_name = ", ".join(str(p) for p in prop_name)
                    formatted_val = str(val) if val is not None else ""
                    if formatted_val == BREAKDOWN_OTHER_STRING_LABEL:
                        formatted_val = BREAKDOWN_OTHER_DISPLAY
                    elif formatted_val == BREAKDOWN_NULL_STRING_LABEL:
                        formatted_val = BREAKDOWN_NULL_DISPLAY
                    line[prop_name] = formatted_val

                if item.get("aggregated_value") is not None:
                    line["Total Sum"] = item.get("aggregated_value")
                elif item.get("data"):
                    labels = label_item.get("labels", []) if label_item else []
                    for index, data in enumerate(item["data"]):
                        if index < len(labels):
                            line[labels[index]] = data

                yield line

            return
    elif results and isinstance(results, dict):
        if "bins" in results:
            for bin_entry in results["bins"]:
                if isinstance(bin_entry, (list, tuple)) and len(bin_entry) >= 2:
                    yield {"bin": bin_entry[0], "value": bin_entry[1]}
            return

    # Pagination object
    yield from results
    return


class UnexpectedEmptyJsonResponse(Exception):
    pass


def _raise_invalid_export_authorization(exported_asset: ExportedAsset, reason: str) -> NoReturn:
    logger.error(
        "csv_exporter.invalid_authentication_source",
        exported_asset_id=exported_asset.id,
        reason=reason,
    )
    raise ValueError("This export could not verify its original authorization. Create a new export and try again.")


def get_from_insights_api(exported_asset: ExportedAsset, limit: int, resource: dict) -> Generator[Any]:
    path: str = resource["path"]
    method: str = resource.get("method", "GET")
    body = resource.get("body", None)
    if method.upper() != "GET" or body is not None:
        logger.error(
            "csv_exporter.unsupported_api_request",
            exported_asset_id=exported_asset.id,
            method=method,
            has_body=body is not None,
        )
        raise ValueError("This export request is no longer supported. Create a new export and try again.")
    source_authentication = exported_asset.source_authentication
    if source_authentication is None:
        _raise_invalid_export_authorization(exported_asset, "missing_authentication_source")
    next_url = None
    token_payload: dict[str, int | str | None] = {"id": exported_asset.created_by_id}
    if source_authentication == ExportedAsset.SourceAuthentication.PERSONAL_API_KEY:
        if not exported_asset.source_credential_id:
            _raise_invalid_export_authorization(exported_asset, "missing_personal_api_key")
        token_payload["personal_api_key_id"] = exported_asset.source_credential_id
    elif source_authentication == ExportedAsset.SourceAuthentication.OAUTH_ACCESS_TOKEN:
        if not exported_asset.source_credential_id:
            _raise_invalid_export_authorization(exported_asset, "missing_oauth_access_token")
        token_payload["oauth_access_token_id"] = exported_asset.source_credential_id
    elif source_authentication != ExportedAsset.SourceAuthentication.SESSION:
        _raise_invalid_export_authorization(exported_asset, "unsupported_authentication_source")
    token_audience = (
        PosthogJwtAudience.IMPERSONATED_USER
        if source_authentication == ExportedAsset.SourceAuthentication.SESSION
        else PosthogJwtAudience.DELEGATED_USER
    )
    access_token = encode_jwt(
        token_payload,
        datetime.timedelta(minutes=15),
        token_audience,
    )
    team_id = exported_asset.team_id
    project_id = exported_asset.team.project_id
    total = 0
    while total < CSV_EXPORT_LIMIT:
        try:
            response = make_api_call(
                access_token,
                body,
                limit,
                method,
                next_url,
                path,
                team_id=team_id,
                project_id=project_id,
            )
        except HTTPError as e:
            # The underlying resource (e.g. a cohort) can be deleted or become unresolvable
            # mid-export, which surfaces as a 404 partway through pagination. Treat that as
            # end-of-data and return what we have rather than failing the whole export.
            # A 404 on the first page is a different thing: the path never resolved, so
            # there is nothing to return and an empty file would read as a successful export.
            if e.response is not None and e.response.status_code == 404 and total > 0:
                logger.warning(
                    "csv_exporter.resource_gone",
                    exc=e,
                    exc_info=True,
                    path=path,
                    next_url=next_url,
                    total=total,
                )
                break

            if "Query size exceeded" not in e.response.text:
                raise

            if limit <= CSV_EXPORT_BREAKDOWN_LIMIT_LOW:
                break  # Already tried with the lowest limit, so return what we have

            # If error message contains "Query size exceeded", we try again with a lower limit
            limit = int(limit / 2)
            logger.warning(
                "csv_exporter.query_size_exceeded",
                exc=e,
                exc_info=True,
                response_text=e.response.text,
                limit=limit,
            )
            continue

        # Figure out how to handle funnel polling....
        data = response.json()

        if data is None:
            unexpected_empty_json_response = UnexpectedEmptyJsonResponse("JSON is None when calling API for data")
            logger.error(
                "csv_exporter.json_was_none",
                exc=unexpected_empty_json_response,
                exc_info=True,
                response_text=response.text,
            )

            raise unexpected_empty_json_response

        # A saved insight's results name their series only through the query that the insights API returns with them.
        query = data.get("query")
        series_query = _series_query(query) if isinstance(query, dict) else None
        csv_rows = list(
            _convert_response_to_csv_data(
                data,
                series_query=series_query,
                action_names=get_action_names(exported_asset.team, series_query) if series_query else None,
            )
        )
        total += len(csv_rows)
        yield from csv_rows

        if not data.get("next") or not csv_rows:
            break

        next_url = data.get("next")


def _query_supports_limit(query: dict) -> bool:
    # A HogQL export runs as one query up to the export cap. Paging it by offset would rerun an
    # unordered query per page, which can skip or repeat rows.
    if not query.get("kind") or query.get("kind") == NodeKind.HOG_QL_QUERY:
        return False
    try:
        QuerySchemaRoot.model_validate({**query, "limit": 1})
        return True
    except ValidationError:
        return False


def get_from_query(
    exported_asset: ExportedAsset, limit: int, resource: dict, analytics_props: Optional[AnalyticsProps] = None
) -> Generator[Any]:
    query = resource.get("source")
    assert query is not None

    breakdown_filter = query.get("breakdownFilter") if query else None
    series_query = _series_query(query)
    action_names = get_action_names(exported_asset.team, series_query)
    supports_limit = _query_supports_limit(query)

    total = 0
    cursor: str | None = None
    offset = 0

    while total < CSV_EXPORT_LIMIT:
        # Build paginated query
        paginated_query = query.copy()
        if supports_limit:
            paginated_query["limit"] = QUERY_PAGE_SIZE
            if cursor is None and offset > 0:
                paginated_query["offset"] = offset

        try:
            query_response = process_query_dict(
                team=exported_asset.team,
                query_json=paginated_query,
                limit_context=LimitContext.EXPORT,
                execution_mode=ExecutionMode.CALCULATE_BLOCKING_ALWAYS,
                # Background export (no request user); attribute the read to the export owner so
                # warehouse HogQL access control resolves against their access.
                user=exported_asset.created_by,
                pagination_cursor=cursor,
                analytics_props=analytics_props,
            )
        except ClickHouseQuerySizeExceeded:
            if "breakdownFilter" not in query or limit <= CSV_EXPORT_BREAKDOWN_LIMIT_LOW:
                raise

            # HACKY: Adjust the breakdown_limit in the query
            limit = int(limit / 2)
            query["breakdownFilter"]["breakdown_limit"] = limit
            continue

        if isinstance(query_response, BaseModel):
            response_dict = query_response.model_dump(by_alias=True)
        else:
            response_dict = query_response

        if response_dict.get("error"):
            raise Exception(f"Query failed: {response_dict['error']}")

        rows = list(
            _convert_response_to_csv_data(
                response_dict, breakdown_filter=breakdown_filter, series_query=series_query, action_names=action_names
            )
        )
        rows = rows[: CSV_EXPORT_LIMIT - total]
        total += len(rows)
        yield from rows

        if not supports_limit or total >= CSV_EXPORT_LIMIT or len(rows) == 0:
            break

        next_cursor = response_dict.get("nextCursor") or response_dict.get("next_cursor")
        has_more = response_dict.get("hasMore", False)

        if next_cursor:
            # Priority 1: Cursor pagination
            cursor = next_cursor
        elif has_more and cursor is None:
            # Priority 2: Offset pagination
            offset += QUERY_PAGE_SIZE
        else:
            # No more pages
            break


def _iter_rows(
    exported_asset: ExportedAsset, limit: int, analytics_props: Optional[AnalyticsProps] = None
) -> Generator[Any]:
    resource = exported_asset.export_context or {}

    if resource.get("source"):
        yield from get_from_query(exported_asset, limit, resource, analytics_props=analytics_props)
    else:
        # Legacy path for PersonsNode exports (uses API path instead of HogQL source).
        # PersonsNode was migrated to ActorsQuery in migration 0459, so this path
        # should rarely be hit in practice.
        yield from get_from_insights_api(exported_asset, CSV_EXPORT_BREAKDOWN_LIMIT_INITIAL, resource)


def _format_csv_cell(value: object) -> str:
    """Keep a labeled field in one cell, using the same text as the viewer."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(_format_csv_cell(item) for item in value)
    if isinstance(value, datetime.datetime):
        return JSONEncoder().default(value)
    if isinstance(value, (bool, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), cls=JSONEncoder)
    if isinstance(value, float):
        # JavaScript uses fixed notation in [1e-6, 1e21) and unpadded exponents elsewhere.
        if value == 0:
            return "0"
        if 1e-6 <= abs(value) < 1e21:
            return format(Decimal(str(value)), "f").removesuffix(".0")
        return str(value).replace("e-0", "e-")
    return str(value)


def _write_rows_to_jsonl(
    jsonl_file: Any, exported_asset: ExportedAsset, limit: int, analytics_props: Optional[AnalyticsProps] = None
) -> tuple[int, list[str], set[str]]:
    """Write flattened rows to a JSON lines file, discovering columns as we go.

    Returns:
        Tuple of (row_count, all_keys, seen_keys)
    """
    renderer = CSVRenderer()
    headers = (exported_asset.export_context or {}).get("csv_headers", {})
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    row_count = 0

    for row in _iter_rows(exported_asset, limit, analytics_props=analytics_props):
        if headers:
            # Only explicit cells stay atomic. Other fields still expand into nested keys.
            row = {**row, **{key: _format_csv_cell(row.get(key)) for key in headers}}
        flat_row = dict(renderer.flatten_item(row))

        for key in flat_row.keys():
            if key not in seen_keys:
                seen_keys.add(key)
                all_keys.append(key)

        json.dump(flat_row, jsonl_file, default=str)
        jsonl_file.write("\n")
        row_count += 1

    grouped_keys = _group_columns_by_prefix(all_keys)

    return row_count, grouped_keys, seen_keys


def _determine_columns(user_columns: list[str], all_keys: list[str], seen_keys: set[str]) -> list[str]:
    """Determine the final column order based on user preferences and discovered keys."""
    if not user_columns:
        return all_keys

    columns = []
    for col in user_columns:
        # Always check for nested keys that start with this prefix
        # This handles the case where some rows have null values (adding 'col' to seen_keys)
        # while others have nested objects (adding 'col.nested.path' to all_keys)
        nested_keys = [key for key in all_keys if key.startswith(col + ".")]
        if nested_keys:
            # Include nested keys to capture the expanded data
            columns.extend(nested_keys)
        if col in seen_keys:
            # Also include the base column if it exists (for rows with null/primitive values)
            columns.append(col)
        elif not nested_keys:
            # Include the column even if it doesn't exist in data (will be empty)
            columns.append(col)
    return columns


def _export_tabular(
    exported_asset: ExportedAsset, limit: int, writer: TabularWriter, analytics_props: Optional[AnalyticsProps] = None
) -> None:
    """Export data using the provided writer."""
    user_columns = (exported_asset.export_context or {}).get("columns", [])

    with _buffer_rows(exported_asset, limit, analytics_props=analytics_props) as buffer:
        if buffer.row_count == 0:
            columns = user_columns if user_columns else ["error"]
            writer.write_header(columns)
            if user_columns:
                writer.write_row({})  # empty row
            else:
                writer.write_row({"error": "No data available or unable to format for export."})
        else:
            columns = _determine_columns(user_columns, buffer.columns, buffer.seen_keys)
            writer.write_header(columns)
            for row in buffer:
                writer.write_row(row)

    path = writer.finish()
    try:
        save_content_from_file(exported_asset, path)
    finally:
        os.unlink(path)


def get_limit_param_key(path: str) -> str:
    query = QueryDict(path)
    breakdown = query.get("breakdown", None)
    return "breakdown_limit" if breakdown is not None else "limit"


# Route prefixes the product sends for path-based exports, and the pagination links they return.
# A prefix match: any GET under the export's own team is allowed, not a fixed set of endpoints.
_TEAM_SCOPED_EXPORT_PATH = re.compile(r"^/api/(?P<kind>projects|environments)/(?P<id>[0-9]+)/")
# The legacy cohort route carries no team id; the endpoint resolves the team itself.
_UNSCOPED_EXPORT_PATHS = (re.compile(r"^/api/cohort/[0-9]+/persons/?$"),)


def is_allowed_export_url(request_url: str, team_id: int, project_id: int) -> bool:
    parsed = urlparse(request_url)
    site_url = urlparse(settings.SITE_URL)
    # Compared the way absolute_uri compares them, so host casing in a pagination link doesn't matter.
    if (parsed.scheme, parsed.hostname, parsed.port) != (site_url.scheme, site_url.hostname, site_url.port):
        return False

    path = parsed.path
    if any(segment in (".", "..") for segment in unquote(path).split("/")):
        return False

    site_path = site_url.path.rstrip("/")
    if site_path:
        if not path.startswith(f"{site_path}/"):
            return False
        path = path.removeprefix(site_path)

    team_scoped = _TEAM_SCOPED_EXPORT_PATH.match(path)
    if team_scoped:
        allowed_ids = (team_id,) if team_scoped["kind"] == "environments" else (team_id, project_id)
        return int(team_scoped["id"]) in allowed_ids
    return any(pattern.match(path) for pattern in _UNSCOPED_EXPORT_PATHS)


def make_api_call(
    access_token: str,
    body: Any,
    limit: int,
    method: str,
    next_url: Optional[str],
    path: str,
    team_id: int,
    project_id: int,
) -> requests.models.Response:
    request_url: str = absolute_uri(next_url or path)
    if not is_allowed_export_url(request_url, team_id, project_id):
        logger.warning(
            "csv_exporter.path_not_allowlisted",
            team_id=team_id,
            request_path=urlparse(request_url).path,
            is_next_url=next_url is not None,
        )
        raise ValueError("This export request is no longer supported. Create a new export and try again.")
    url = add_query_params(
        request_url,
        {get_limit_param_key(request_url): str(limit), "is_csv_export": "1"},
    )
    response = requests.request(
        method=method.lower(),
        url=url,
        json=body,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=60,
        # The allowlist checked only this URL, and a redirect would take the request elsewhere.
        allow_redirects=False,
    )
    if 300 <= response.status_code < 400:
        logger.warning(
            "csv_exporter.redirect_refused",
            team_id=team_id,
            request_path=urlparse(request_url).path,
            status_code=response.status_code,
        )
        raise ValueError("This export request is no longer supported. Create a new export and try again.")
    response.raise_for_status()
    return response


def export_tabular(
    exported_asset: ExportedAsset, limit: Optional[int] = None, source: Optional[EventSource] = None
) -> None:
    if not limit:
        limit = CSV_EXPORT_BREAKDOWN_LIMIT_INITIAL

    analytics_props: AnalyticsProps = {"source": source or EventSource.EXPORT}

    try:
        with EXPORT_TIMER.labels(type=exported_asset.export_format).time():
            if exported_asset.export_format == ExportedAsset.ExportFormat.CSV:
                headers = (exported_asset.export_context or {}).get("csv_headers")
                _export_tabular(exported_asset, limit, CsvWriter(headers), analytics_props=analytics_props)
            elif exported_asset.export_format == ExportedAsset.ExportFormat.XLSX:
                _export_tabular(exported_asset, limit, ExcelWriter(), analytics_props=analytics_props)
            else:
                raise NotImplementedError(f"Export to format {exported_asset.export_format} is not supported")
    except Exception as e:
        if exported_asset:
            team_id = str(exported_asset.team.id)
        else:
            team_id = "unknown"

        logger.error("csv_exporter.failed", exception=e, exc_info=True)
        # A revoked creator's access-denied error is a known limitation - report it as an event
        # rather than surfacing it in error tracking.
        if isinstance(e, TableAccessDeniedError) and creator_access_revoked(
            exported_asset.created_by, exported_asset.team
        ):
            report_creator_access_revoked(
                user=exported_asset.created_by,
                team=exported_asset.team,
                source="export",
                error=e,
                properties={
                    "exported_asset_id": exported_asset.id,
                    "insight_id": exported_asset.insight_id,
                    "dashboard_id": exported_asset.dashboard_id,
                },
            )
        # A broken saved query is the user's to fix, and the asset already records it.
        elif is_reportable_export_failure(e):
            capture_exception(e, additional_properties={"task": "csv_export", "team_id": team_id})
        raise
