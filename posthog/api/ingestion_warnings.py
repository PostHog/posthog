import json
from datetime import timedelta
from typing import Any

from django.utils.timezone import now

from rest_framework import viewsets
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.documentation import _FallbackSerializer
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.query_tagging import Feature, Product, tags_context

# Stored schema_validation_failed rows can contain the rejected property value as `actualValue`.
# Remove it on read, so that the API does not return values that property access controls hide.
_SCHEMA_VALIDATION_FAILED = "schema_validation_failed"


def parse_warning_details(warning_type: str, raw_details: str) -> Any:
    details = json.loads(raw_details)
    if warning_type == _SCHEMA_VALIDATION_FAILED and isinstance(details, dict):
        errors = details.get("errors")
        if isinstance(errors, list):
            details["errors"] = [
                {key: value for key, value in error.items() if key != "actualValue"}
                if isinstance(error, dict)
                else error
                for error in errors
            ]
    return details


class IngestionWarningsViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    scope_object = "INTERNAL"
    serializer_class = _FallbackSerializer

    def list(self, request: Request, **kw) -> Response:
        start_date = now() - timedelta(days=30)
        query = """
            SELECT
                type,
                count(details) as total_count,
                arraySlice(groupArray((details, timestamp)), 1, 50) as top_50_recent_examples,
                groupUniqArray((day_count, day)) as daily_counts
            FROM
                (
                    SELECT
                        type,
                        details,
                        timestamp,
                        toDate(timestamp) as day,
                        count(details) OVER (PARTITION BY type, toDate(timestamp)) as day_count
                    FROM
                        ingestion_warnings
                    WHERE
                        team_id = %(team_id)s
                        AND timestamp > %(start_date)s
                        AND (
                    %(search)s IS NULL OR positionUTF8(details, %(search)s) > 0 OR positionUTF8(type, %(search)s) > 0
                        )
                    ORDER BY
                        type,
                        timestamp DESC
                )
            GROUP BY
                type
        """
        with tags_context(product=Product.INGESTION, feature=Feature.INGESTION_WARNINGS, team_id=self.team_id):
            warning_events = sync_execute(
                query,
                {
                    "team_id": self.team_id,
                    "start_date": start_date.strftime("%Y-%m-%d %H:%M:%S"),
                    "search": request.GET.get("q", None),
                },
            )

        return Response({"results": _calculate_summaries(warning_events)})


def _calculate_summaries(
    warning_events: list[tuple[str, int, list[tuple[str, Any]], list[tuple[int, Any]]]],
) -> list[dict[str, Any]]:
    summaries: dict[str, dict[str, Any]] = {}
    for warning_type, count, examples, sparkline in warning_events:
        summaries[warning_type] = {
            "type": warning_type,
            "lastSeen": examples[0][1] if examples else None,
            "sparkline": sparkline,
            "warnings": [
                {
                    "type": warning_type,
                    "timestamp": timestamp,
                    "details": parse_warning_details(warning_type, details),
                }
                for details, timestamp in examples
            ],
            "count": count,
        }

    return sorted(summaries.values(), key=lambda summary: summary["lastSeen"], reverse=True)
