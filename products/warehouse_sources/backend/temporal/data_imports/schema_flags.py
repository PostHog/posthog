"""Rollout flags for the import pipeline, per schema or per team.

A leaf module (no deltalake/pyarrow, no pipeline imports) so an activity can gate on a flag
without pulling the Delta stack into its import graph.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from django.db import InterfaceError, OperationalError

import posthoganalytics

from posthog.exceptions_capture import capture_exception
from posthog.temporal.common.utils import retry_on_db_connection_drop

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource


def is_schema_flag_enabled(schema: ExternalDataSchema, flag: str, *, raise_on_error: bool = False) -> bool:
    """Evaluate a rollout flag for this schema.

    `schema_id`, `team_id`, and `source_type` are passed as person properties so the flag can be
    released to a single table — set a release condition `schema_id = <id>` to dogfood a feature
    on one schema before rolling out by team/org/project.

    ``raise_on_error`` behaves as it does in `is_team_flag_enabled`.
    """
    return _is_flag_enabled_for_team(
        schema.team_id,
        flag,
        lambda: {
            "schema_id": str(schema.id),
            "team_id": str(schema.team_id),
            "source_type": schema.source.source_type,
        },
        raise_on_error=raise_on_error,
    )


def is_team_flag_enabled(team_id: int, flag: str, *, raise_on_error: bool = False) -> bool:
    """Evaluate a rollout flag for a whole team, released by team, project or organization.

    By default never raises: an evaluation failure means the flag is off. With ``raise_on_error``, a
    failure is still captured but then re-raised, so a caller that caches the result can tell a failed
    evaluation from a flag that is off.
    """
    return _is_flag_enabled_for_team(team_id, flag, lambda: {"team_id": str(team_id)}, raise_on_error=raise_on_error)


def is_global_flag_enabled(flag: str) -> bool:
    """Evaluate a flag that is on or off for every team at once, such as a kill switch. Off on any failure."""
    try:
        return bool(
            posthoganalytics.feature_enabled(
                flag, "warehouse-sources", only_evaluate_locally=False, send_feature_flag_events=False
            )
        )
    except Exception as e:
        capture_exception(e)
        return False


def is_source_flag_enabled(source: ExternalDataSource, flag: str) -> bool:
    """Evaluate a rollout flag for a whole source, for a decision made before its schemas exist.

    `source_id` is passed as a person property, so a flag can be released to a single source.
    """
    return _is_flag_enabled_for_team(
        source.team_id,
        flag,
        lambda: {"team_id": str(source.team_id), "source_type": source.source_type, "source_id": str(source.id)},
    )


# Stops new sync runs, schema discovery, CDC capture, ad-hoc syncs and the API actions that reach the
# source, for the source types it is released to. A run already past the lock finishes, and an
# evaluation outage lets runs through.
WAREHOUSE_SOURCES_PAUSED_FLAG = "warehouse-sources-paused"

SOURCE_TYPE_PAUSED_MESSAGE = (
    "PostHog has paused syncs for this type of source for now. Your synced data is kept, and syncs "
    "start again on their own when the pause ends."
)

NEW_SOURCE_TYPE_PAUSED_MESSAGE = (
    "PostHog has paused setup of new sources of this type for now. You can add this source when the pause ends."
)


class SourceTypePausedError(Exception):
    def __init__(self) -> None:
        super().__init__(SOURCE_TYPE_PAUSED_MESSAGE)


def is_source_type_paused(team_id: int, source_type: str) -> bool:
    """Whether `WAREHOUSE_SOURCES_PAUSED_FLAG` stops this source type for this team.

    Release the flag with a `source_type = <type>` condition, and add a `team_id` condition to pause
    one team only. The check reads no database row. The distinct id names the source type rather
    than a person, so a condition on stored person properties never applies. Never raises: an
    evaluation failure means the source type is not paused.
    """
    try:
        return bool(
            posthoganalytics.feature_enabled(
                WAREHOUSE_SOURCES_PAUSED_FLAG,
                f"warehouse-source-type:{source_type}",
                person_properties={"source_type": str(source_type), "team_id": str(team_id)},
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception as e:
        capture_exception(e)
        return False


def _is_flag_enabled_for_team(
    team_id: int,
    flag: str,
    person_properties: Callable[[], dict[str, str]],
    *,
    raise_on_error: bool = False,
) -> bool:
    from posthog.models import Team  # noqa: PLC0415 — keeps this module importable before app registry setup

    try:
        team = retry_on_db_connection_drop(lambda: Team.objects.only("uuid", "organization_id").get(id=team_id))
    except Team.DoesNotExist:
        return False
    except (OperationalError, InterfaceError) as e:
        # retry_on_db_connection_drop already retried once; a second failure is a genuinely degraded
        # DB, not a bug here. Some callers (repartition_table.py) evaluate this flag with no enclosing
        # try/except, so this function's contract of "never raises, defaults to disabled" must hold on
        # its own.
        capture_exception(e)
        if raise_on_error:
            raise
        return False
    try:
        return bool(
            posthoganalytics.feature_enabled(
                flag,
                str(team.uuid),
                groups={"organization": str(team.organization_id), "project": str(team.id)},
                person_properties=person_properties(),
                group_properties={
                    "organization": {"id": str(team.organization_id)},
                    "project": {"id": str(team.id)},
                },
                only_evaluate_locally=False,
                send_feature_flag_events=False,
            )
        )
    except Exception as e:
        capture_exception(e)
        if raise_on_error:
            raise
        return False
