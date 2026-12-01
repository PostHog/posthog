from datetime import datetime
from functools import lru_cache
from typing import TYPE_CHECKING, Literal

import structlog
import posthoganalytics

from posthog.hogql.database.s3_table import DataWarehouseTable as HogQLDataWarehouseTable
from posthog.hogql.escape_sql import escape_hogql_string

from posthog.dataclasses import frozen

from products.data_modeling.backend.facade.api import (
    IncrementalConfig,
    definition_fingerprint,
    deserialize_watermark,
    get_incremental_config,
    get_incremental_state,
    is_materialization_fresh,
)
from products.data_modeling.backend.facade.models import DataModelingJob, DataWarehouseSavedQuery
from products.engineering_analytics.backend.facade.contracts import MATERIALIZED_VIEWS_FEATURE_FLAG, CIDataFreshness
from products.engineering_analytics.backend.logic.queries._workflow_filters import WIDEST_SCAN_FLOOR_SLACK
from products.engineering_analytics.backend.logic.sources import GitHubTables, resolve_job_source_tables
from products.engineering_analytics.backend.logic.views import ci_rows, depot_ci, workflow_jobs, workflow_runs
from products.engineering_analytics.backend.logic.views.incremental_floor import SEED_LOOKBACK
from products.warehouse_sources.backend.facade.api import import_started_before
from products.warehouse_sources.backend.facade.types import DataWarehouseManagedViewSetKind

if TYPE_CHECKING:
    from posthog.hogql.database.database import Database

    from posthog.models.team import Team

logger = structlog.get_logger(__name__)

MAX_MATERIALIZATION_AGE = ci_rows.SYNC_FREQUENCY * 2


def ci_tables(tables: GitHubTables, depot: depot_ci.DepotJobAttempts | None) -> list[str]:
    names = [tables.pull_requests, tables.workflow_runs, tables.workflow_jobs]
    if depot is not None:
        names.append(depot.table)
    return [name for name in names if name]


def _readable(catalog: "Database", name: str) -> bool:
    return catalog.has_table(name) and not catalog.is_table_access_denied(name)


@lru_cache(maxsize=32)
def _definition_fingerprint(sql: str, config: IncrementalConfig) -> str | None:
    return definition_fingerprint({"query": sql}, config)


def materialized_views_enabled(team: "Team") -> bool | None:
    org_id = str(team.organization_id)
    project_id = str(team.id)
    try:
        return posthoganalytics.feature_enabled(
            MATERIALIZED_VIEWS_FEATURE_FLAG,
            str(team.uuid),
            groups={"organization": org_id, "project": project_id},
            group_properties={"organization": {"id": org_id}, "project": {"id": project_id}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("engineering_analytics_materialized_flag_unavailable", team_id=team.id, exc_info=True)
        return None


def _log_fallback(
    team: "Team",
    tables: GitHubTables,
    view: str,
    gate: Literal["build_missing_or_stale", "definition_mismatch", "catalog_table_mismatch"],
) -> None:
    # A fallback read still returns correct rows, so only this event shows that the stored views stopped serving.
    logger.warning(
        "engineering_analytics_stored_ci_fallback", team_id=team.id, source_id=tables.source_id, view=view, gate=gate
    )


@frozen
class MaterializedCI:
    source_id: str
    repository: str
    freshness: CIDataFreshness
    cache_scope: str
    # The creation time of the oldest row both views hold.
    covers_from: datetime

    @classmethod
    def resolve(
        cls,
        *,
        team: "Team",
        tables: GitHubTables,
        depot: depot_ci.DepotJobAttempts | None,
        catalog: "Database",
    ) -> "MaterializedCI | None":
        if not tables.workflow_jobs or materialized_views_enabled(team) is not True:
            return None
        sources = resolve_job_source_tables(team)
        selected = next(
            (
                source
                for source in sources
                if source.source_id == tables.source_id and source.repository.casefold() == tables.repository.casefold()
            ),
            None,
        )
        # Stored rows embed the system resolver's Depot selection, which can differ from the caller's.
        if (
            selected is None
            or selected.github_workflow_runs != tables.workflow_runs
            or selected.github_workflow_jobs != tables.workflow_jobs
            or selected.pull_requests != tables.pull_requests
            or selected.depot_job_attempts != depot
        ):
            return None
        raw_tables = ci_tables(tables, depot)
        if not all(_readable(catalog, name) for name in raw_tables):
            return None

        # A refresh publishes only on completion, so a running or failed one leaves the previous build readable.
        newest_build = {
            job.saved_query.name: job
            for job in DataModelingJob.objects.filter(
                team_id=team.id,
                status=DataModelingJob.Status.COMPLETED,
                engine=DataModelingJob.Engine.CLICKHOUSE,
                saved_query__team_id=team.id,
                saved_query__origin=DataWarehouseSavedQuery.Origin.MANAGED_VIEWSET,
                saved_query__managed_viewset__kind=DataWarehouseManagedViewSetKind.ENGINEERING_ANALYTICS,
                saved_query__deleted=False,
                saved_query__is_materialized=True,
                saved_query__table__deleted=False,
                saved_query__name__in=(ci_rows.RUNS_VIEW_NAME, ci_rows.JOBS_VIEW_NAME),
            )
            .select_related("saved_query__table")
            .order_by("saved_query__name", "-last_run_at")
            .distinct("saved_query__name")
            if job.saved_query is not None
        }
        # A team that never built the views is not enrolled or waits for its first build, which is no fault.
        if not newest_build:
            return None
        expected = ci_rows.build_views(sources)
        materialized_at: dict[str, datetime] = {}
        started_at: dict[str, datetime] = {}
        seeded_at: list[datetime] = []
        for name, fields, config, sql in (
            (ci_rows.RUNS_VIEW_NAME, ci_rows.RUN_FIELDS, ci_rows.RUN_INCREMENTAL_CONFIG, expected.runs),
            (ci_rows.JOBS_VIEW_NAME, ci_rows.JOB_FIELDS, ci_rows.JOB_INCREMENTAL_CONFIG, expected.jobs),
        ):
            job = newest_build.get(name)
            view = job.saved_query if job is not None else None
            if (
                job is None
                or view is None
                or view.table is None
                or not is_materialization_fresh(job.last_run_at, int(MAX_MATERIALIZATION_AGE.total_seconds()))
            ):
                _log_fallback(team, tables, name, "build_missing_or_stale")
                return None
            incremental = get_incremental_config(view)
            fingerprint = _definition_fingerprint(sql, incremental) if incremental is not None else None
            state = get_incremental_state(view)
            # Data modeling records this instant when the full build completes, after the build
            # computed its seed floor, so SEED_LOOKBACK before it never reaches past the seed.
            full_refresh_at = deserialize_watermark(state.last_full_refresh_at, "datetime")
            if (
                view.table.team_id != team.id
                or not fields.keys() <= (view.table.columns or {}).keys()
                or view.query != {"kind": "HogQLQuery", "query": sql}
                or view.incremental_config != config
                or fingerprint is None
                or fingerprint != state.definition_fingerprint
                or full_refresh_at is None
            ):
                _log_fallback(team, tables, name, "definition_mismatch")
                return None
            # A caller without access to the view reads the raw tables, which is no fault.
            if not _readable(catalog, name):
                return None
            table = catalog.get_table(name)
            if (
                not isinstance(table, HogQLDataWarehouseTable)
                or table.saved_query_id != str(view.id)
                or table.table_id != str(view.table_id)
                or table.url != view.table.url_pattern
                or table.queryable_folder != view.table.queryable_folder
                or not fields.keys() <= table.fields.keys()
            ):
                _log_fallback(team, tables, name, "catalog_table_mismatch")
                return None
            materialized_at[name] = job.last_run_at
            started_at[name] = job.created_at
            seeded_at.append(full_refresh_at)

        runs_at = materialized_at[ci_rows.RUNS_VIEW_NAME]
        jobs_at = materialized_at[ci_rows.JOBS_VIEW_NAME]
        # Later source syncs do not make an older stored result more current.
        frontiers = import_started_before(team.id, raw_tables, min(started_at.values()))

        def synced_at(table: str) -> datetime | None:
            names = [table, *([depot.table] if depot else [])]
            times = [frontiers.get(name) for name in names]
            return min(time for time in times if time is not None) if all(time is not None for time in times) else None

        return cls(
            source_id=tables.source_id,
            repository=tables.repository.casefold(),
            freshness=CIDataFreshness(
                runs_synced_at=synced_at(tables.workflow_runs), jobs_synced_at=synced_at(tables.workflow_jobs)
            ),
            cache_scope=f"materialized:{runs_at.isoformat()}:{jobs_at.isoformat()}",
            covers_from=max(seeded_at) - SEED_LOOKBACK,
        )

    def covers(self, since: datetime) -> bool:
        """True when every row a read windowed from ``since`` scans was created inside the coverage.

        Coverage is by creation time, so a run created before it and rerun inside the window is
        missing from the stored rows. A naive ``since`` returns False.
        """
        if since.tzinfo is None:
            return False
        return since - WIDEST_SCAN_FLOOR_SLACK >= self.covers_from

    def _scope(self) -> str:
        return (
            f"source_id = {escape_hogql_string(self.source_id)} AND repository = {escape_hogql_string(self.repository)}"
        )

    def runs(self, *, started_floor: bool = False, include_shells: bool = False) -> str:
        columns = [column for column in ci_rows.RUN_COLUMNS if column != "is_handoff_shell"]
        floor = " AND run_started_at_raw >= {run_started_floor}" if started_floor else ""
        shells = "" if include_shells else " AND NOT is_handoff_shell"
        return f"""SELECT {", ".join(columns)}, {workflow_runs.STOPPED_REPORTING_SQL} AS stopped_reporting
            FROM {ci_rows.RUNS_VIEW_NAME} WHERE {self._scope()}{shells}{floor}"""

    def jobs(self, *, created_floor: bool = False, with_cost: bool = False) -> str:
        columns = (
            [column for column in ci_rows.JOB_COLUMNS if column != "is_handoff_shell"]
            if with_cost
            else workflow_jobs.COLUMNS
        )
        floor = " AND created_at_raw >= {job_created_floor}" if created_floor else ""
        return f"""SELECT {", ".join(columns)} FROM {ci_rows.JOBS_VIEW_NAME}
            WHERE {self._scope()} AND NOT is_handoff_shell{floor}"""
