import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from django.apps import apps
from django.db import connections

import structlog
from prometheus_client import Gauge, Histogram

from posthog.cache_utils import cache_for
from posthog.models.async_migration import is_async_migration_complete
from posthog.models.instance_setting import get_instance_setting
from posthog.models.person.team_delete_batch_slots import TeamDeletePersonsBatchSlots
from posthog.models.utils import transaction_with_timeouts

from products.ai_training.backend.facade.api import queue_training_deletion
from products.dashboards.backend.facade.api import delete_widget_tiles_for_teams
from products.error_tracking.backend.facade import api as error_tracking_facade
from products.event_definitions.backend.facade.api import delete_event_properties_for_team
from products.event_definitions.backend.models import EventDefinition
from products.ui_customization.backend.facade.api import delete_fragments_for_teams

logger = structlog.get_logger(__name__)

# Batch size for the personhog batch-delete RPCs on the largest team-scoped tables
# (personless distinct IDs, hash-key-overrides). Kept well below 10000 to bound
# how much work a single DELETE holds locks for.
TEAM_DELETE_BATCH_SIZE = 2000

# A timed-out delete_team_records attempt keeps running in its worker thread, with its transaction open. These
# limits make a retry fail fast instead of queueing behind that transaction, and stop any cascade or purge batch
# statement from holding its locks for long. Both stay well below the activity's 10-minute start-to-close timeout.
TEAM_RECORDS_LOCK_TIMEOUT_MS = 30_000
TEAM_RECORDS_STATEMENT_TIMEOUT_MS = 120_000

# The personhog router sends a request again after BACKEND_TIMEOUT_MS, so a persons batch must finish
# within one attempt even when the replica runs few chunks at once on a slow persons writer.
TEAM_DELETE_PERSONS_BATCH_SIZE = 600

# Per-call gRPC deadline for the team-deletion bulk-delete RPCs. Their default is the 5s
# client deadline meant for point lookups, but a single batch DELETE against a
# multi-billion-row, delete-churned table (personless distinct IDs, persons, groups,
# hash-key-overrides) can transiently take seconds when autovacuum lags — enough to blow a
# 5s deadline. A DEADLINE_EXCEEDED there fails the whole activity, which then retries the
# batched loop from scratch, so each batch gets a much more generous deadline.
#
# This bounds a *single* batch, not the whole loop — the enclosing Temporal activity's
# start_to_close (HEAVY_ACTIVITY_TIMEOUT, 2h in posthog/temporal/delete_teams/workflows.py)
# is the real bound on the full team deletion. Keep this comfortably below that: a wedged
# single batch then surfaces DEADLINE_EXCEEDED with plenty of activity budget left for a
# clean retry, and the per-call deadline never coincides with the activity's own timeout
# (which would let a retry start while the previous DELETE is still running in personhog).
# 30 min is orders of magnitude above any healthy single-batch DELETE yet 4x under the 2h
# activity bound.
TEAM_DELETE_RPC_TIMEOUT_SECONDS = 30 * 60

TEAM_DELETE_PERSONS_JOBS_ACTIVE = Gauge(
    "posthog_team_delete_persons_jobs_active",
    "Team deletions in the persons phase on this worker, including the ones that wait for a batch slot.",
)
TEAM_DELETE_PERSONS_JOBS_WAITING = Gauge(
    "posthog_team_delete_persons_jobs_waiting",
    "Team deletions on this worker that wait for a persons batch slot now.",
)
TEAM_DELETE_PERSONS_SLOT_WAIT_SECONDS = Histogram(
    "posthog_team_delete_persons_slot_wait_seconds",
    "Time that a team deletion persons batch waited for a batch slot.",
    buckets=(0.1, 1, 10, 60, 300, 900, 3600, float("inf")),
)

# Out of Django state since replay/0002, so the Team cascade cannot reach it. Delete with the table.
RETIRED_SESSION_SUMMARY_TABLES = ("ee_single_session_summary",)
# Child-first order for legacy loop tables retained outside Django state until their safe drop.
RETIRED_LOOP_TABLES = ("posthog_task_loop_fire", "posthog_task_loop_trigger", "posthog_task_loop")
# Out of Django state since warehouse_sources/0199, so the Team cascade cannot reach it. It holds encrypted
# source credentials. Delete with the table.
RETIRED_WAREHOUSE_SOURCE_INPUTS_BACKUP_TABLES = ("warehouse_sources_externaldatasourceinputsbackup",)
# Out of Django state since user_interviews/0011, so the Team cascade cannot reach them. They hold interviewee
# emails and transcripts. Child-first order. Delete with the tables.
RETIRED_USER_INTERVIEW_TABLES = (
    "user_interviews_userinterview",
    "user_interviews_intervieweecontext",
    "user_interviews_userinterviewtopic",
)


class TeamPurgeStopped(Exception):
    """A team purge stopped between batches because its caller asked it to, so the purge is incomplete."""


actions_that_require_current_team = [
    "rotate_heatmaps_screenshot_secret",
    "reset_token",
    "generate_conversations_public_token",
    "default_release_conditions",
    "experiments_config",
    "default_evaluation_contexts",
    "evaluation_context_suggestions",
    "logs_config",
    "tracing_config",
]


def delete_bulky_postgres_data(team_ids: list[int]):
    "Efficiently delete large tables for teams from postgres. Using normal CASCADE delete here can time out"
    # Each phase is its own batched helper so the Temporal deletion workflow can run them
    # as separate, individually-retryable activities while Celery keeps calling them in sequence.
    _delete_misc_small_tables_for_teams(team_ids)
    delete_fragments_for_teams(team_ids)
    _delete_event_properties_for_teams(team_ids)
    _delete_cohort_members_for_all_teams(team_ids)
    _delete_groups_for_teams(team_ids)
    _delete_group_type_mappings_for_teams(team_ids)

    # Delete Person + PersonDistinctId via personhog RPC (handles both tables).
    _delete_persons_for_teams(team_ids)


def _delete_misc_small_tables_for_teams(team_ids: list[int], should_stop: Callable[[], bool] | None = None) -> None:
    """Batch-delete the per-team tables that have no dedicated bulk path.

    These previously used a single unbatched DELETE each, which could hit a statement
    timeout or hold a long lock on very large teams. _raw_delete_batch keeps every
    statement bounded.
    """
    from posthog.models.file_system.file_system_view_log import FileSystemViewLog

    from products.data_modeling.backend.facade.models import Edge, Node
    from products.early_access_features.backend.models import EarlyAccessFeature
    from products.growth.backend.facade import api as growth_facade
    from products.product_analytics.backend.facade import api as product_analytics_facade
    from products.today.backend.facade import api as today_facade
    from products.web_analytics.backend.facade import health_rollups as web_analytics_health_rollups

    error_tracking_fingerprint = apps.get_model("error_tracking", "ErrorTrackingIssueFingerprintV2")

    # Data modeling Edge/Node must be deleted before the Team row: Team cascades to
    # DataWarehouseSavedQuery, which has PROTECT on delete.
    _raw_delete_batch(Edge.objects.filter(team_id__in=team_ids))
    _raw_delete_batch(Node.objects.filter(team_id__in=team_ids))
    # A widget tile has PROTECT on its widget, which the Team cascade deletes, so tiles go first.
    delete_widget_tiles_for_teams(team_ids)
    _raw_delete_batch(FileSystemViewLog.objects.filter(team_id__in=team_ids))
    _raw_delete_batch(EarlyAccessFeature.objects.filter(team_id__in=team_ids))
    _raw_delete_batch(error_tracking_fingerprint.objects.filter(team_id__in=team_ids))
    # Highlights carry team_id as a plain integer, so nothing cascades to them.
    today_facade.delete_highlights_for_teams(team_ids)
    product_analytics_facade.delete_agent_insight_reads_for_teams(team_ids)
    growth_facade.delete_sdk_version_rollups_for_teams(team_ids)
    web_analytics_health_rollups.delete_health_rollups_for_teams(team_ids)
    # FeatureFlagHashKeyOverride references Person, so it must go before persons are deleted.
    _delete_hash_key_overrides_for_teams(team_ids)
    _delete_llm_evaluations_for_teams(team_ids)
    _delete_event_definitions_for_teams(team_ids, should_stop=should_stop)
    _delete_stack_frames_and_symbol_sets_for_teams(team_ids, should_stop=should_stop)
    _delete_retired_session_summaries_for_teams(team_ids)
    _delete_retired_loops_for_teams(team_ids)
    _delete_retired_warehouse_source_inputs_backups_for_teams(team_ids)


def _delete_llm_evaluations_for_teams(team_ids: list[int]) -> None:
    """Delete LLM-analytics Evaluation rows before the Team cascade reaches them.

    The Evaluation model recurses infinitely when materialized with `enabled`/`status` loaded
    deferred (an upstream model bug): reading a deferred one re-fetches the row, which builds a new
    partially-deferred instance, which reads the other deferred field, and so on. The Team cascade's
    SET_NULL on `Evaluation.model_configuration` materializes the rows exactly that way, so team
    deletion hits a RecursionError. Deleting the rows here through the ORM avoids it: a plain
    queryset delete fetches full rows (no deferred read) and cascades the children (e.g.
    EvaluationReport), so nothing is left for the Team cascade to materialize.
    """
    from products.ai_observability.backend.models.evaluations import Evaluation

    Evaluation.objects.filter(team_id__in=team_ids).delete()


def _delete_event_definitions_for_teams(
    team_ids: list[int], should_stop: Callable[[], bool] | None = None, batch_size: int = 10000
) -> None:
    """Delete the teams' event definitions in batches before the Team cascade reaches them.

    The cascade loads every event definition of a team into memory at once, so a team with millions of them
    runs the worker out of memory. A queryset delete per batch keeps memory bounded, and it still cascades to
    the rows that reference each definition, such as EnterpriseEventDefinition.

    Each batch resumes the (team_id, name) index walk at the last name it deleted, so no batch reads the index
    entries of rows that earlier batches deleted. ``should_stop`` is checked before each batch.
    """
    for team_id in team_ids:
        last_name = ""
        while True:
            if should_stop is not None and should_stop():
                raise TeamPurgeStopped(f"The event definition purge of team {team_id} stopped before it finished")
            with transaction_with_timeouts(TEAM_RECORDS_LOCK_TIMEOUT_MS, TEAM_RECORDS_STATEMENT_TIMEOUT_MS):
                batch = list(
                    EventDefinition.objects.filter(team_id=team_id, name__gte=last_name)
                    .order_by("name")
                    .values_list("id", "name")[:batch_size]
                )
                if batch:
                    EventDefinition.objects.filter(id__in=[row[0] for row in batch]).delete()
            if not batch:
                break
            if len(batch) < batch_size:
                break
            last_name = batch[-1][1]
            time.sleep(0.1)


def _delete_stack_frames_and_symbol_sets_for_teams(
    team_ids: list[int], should_stop: Callable[[], bool] | None = None
) -> None:
    for team_id in team_ids:
        if not error_tracking_facade.delete_stack_frames_and_symbol_sets_for_team(team_id, should_stop=should_stop):
            raise TeamPurgeStopped(f"The stack frame purge of team {team_id} stopped before it finished")


def _delete_retired_session_summaries_for_teams(team_ids: list[int], batch_size: int = 10000) -> None:
    """Batch-delete the teams' rows in the retired session-summary tables."""
    _delete_retired_team_rows(RETIRED_SESSION_SUMMARY_TABLES, team_ids, batch_size)


def _delete_retired_loops_for_teams(team_ids: list[int], batch_size: int = 10000) -> None:
    _delete_retired_team_rows(RETIRED_LOOP_TABLES, team_ids, batch_size)


def _delete_retired_warehouse_source_inputs_backups_for_teams(team_ids: list[int], batch_size: int = 10000) -> None:
    _delete_retired_team_rows(RETIRED_WAREHOUSE_SOURCE_INPUTS_BACKUP_TABLES, team_ids, batch_size)


def _delete_retired_user_interviews_for_teams(team_ids: list[int], batch_size: int = 10000) -> None:
    _delete_retired_team_rows(RETIRED_USER_INTERVIEW_TABLES, team_ids, batch_size)


def _delete_retired_team_rows(tables: tuple[str, ...], team_ids: list[int], batch_size: int) -> None:
    if not team_ids:
        return

    db_connection = connections["default"]
    for table in tables:
        # Table names are module constants; values remain parameterized.
        statement = f'DELETE FROM "{table}" WHERE ctid IN (SELECT ctid FROM "{table}" WHERE team_id = ANY(%s) LIMIT %s)'
        with db_connection.cursor() as cursor:
            cursor.execute("SELECT to_regclass(%s)", [table])
            row = cursor.fetchone()
            if row is None or row[0] is None:
                continue

            while True:
                cursor.execute(statement, [team_ids, batch_size])
                if cursor.rowcount < batch_size:
                    break
                time.sleep(0.1)


def _delete_event_properties_for_teams(
    team_ids: list[int], should_stop: Callable[[], bool] | None = None, batch_size: int = 10000
) -> None:
    """Batch-delete the teams' event properties before the Team cascade, which would delete them in one statement.

    ``should_stop`` is checked before each batch.
    """
    for team_id in team_ids:
        if not delete_event_properties_for_team(team_id, should_stop=should_stop, batch_size=batch_size):
            raise TeamPurgeStopped(f"The event property purge of team {team_id} stopped before it finished")


def _delete_hash_key_overrides_for_teams(team_ids: list[int]) -> None:
    """Delete FeatureFlagHashKeyOverride rows for the given teams via personhog.

    These rows reference Person but have no DB-level cascade (cross-database FK with
    db_constraint=False), so they must be deleted explicitly before the persons are.
    """
    if not team_ids:
        return

    from posthog.personhog_client.client import personhog_call, require_personhog_client
    from posthog.personhog_client.proto import DeleteHashKeyOverridesByTeamsRequest

    client = require_personhog_client()

    def _fn() -> None:
        while True:
            resp = client.delete_hash_key_overrides_by_teams(
                DeleteHashKeyOverridesByTeamsRequest(team_ids=team_ids, batch_size=TEAM_DELETE_BATCH_SIZE),
                timeout=TEAM_DELETE_RPC_TIMEOUT_SECONDS,
            )
            if resp.deleted_count == 0:
                break

    personhog_call(
        "delete_hash_key_overrides_for_teams",
        _fn,
        caller_tag="team-delete/hash-key-overrides",
    )


def _delete_cohort_members_for_all_teams(team_ids: list[int]) -> None:
    # Resolve cohort ids from the default DB first to avoid a cross-database join:
    # CohortPeople lives in persons_db, Cohort in the default db.
    from products.cohorts.backend.models.cohort import Cohort

    cohort_ids = list(Cohort.objects.filter(team_id__in=team_ids).values_list("id", flat=True))
    if cohort_ids:
        _delete_cohort_members_for_teams(team_ids, cohort_ids)


def _delete_persons_for_teams(team_ids: list[int], should_stop: Callable[[], bool] | None = None) -> None:
    """Delete Person + PersonDistinctId rows for teams via personhog RPC.

    The RPC handles PersonDistinctId deletion automatically. ``should_stop`` is checked before each batch
    and while a batch waits for a ``TeamDeletePersonsBatchSlots`` slot. A wait that passes the slot wait
    limit raises ``BatchSlotWaitTimeout``, and the activity retry resumes the purge later.
    """
    from functools import partial

    from posthog.personhog_client.client import personhog_call

    for team_id in team_ids:
        finished = personhog_call(
            "delete_persons_for_team",
            partial(_delete_persons_for_team_via_personhog, team_id, should_stop),
        )
        if not finished:
            raise TeamPurgeStopped(f"The person purge of team {team_id} stopped before it finished")


def _delete_persons_for_team_via_personhog(team_id: int, should_stop: Callable[[], bool] | None = None) -> bool:
    """Return False when ``should_stop`` stopped the loop before every person was deleted."""
    from posthog.personhog_client.client import require_personhog_client
    from posthog.personhog_client.proto import DeletePersonsBatchForTeamRequest

    client = require_personhog_client()
    slots = TeamDeletePersonsBatchSlots(lambda: get_instance_setting("TEAM_DELETE_PERSONS_MAX_CONCURRENT_BATCHES"))

    with TEAM_DELETE_PERSONS_JOBS_ACTIVE.track_inprogress():
        while True:
            if should_stop is not None and should_stop():
                return False
            wait_started = time.monotonic()
            with TEAM_DELETE_PERSONS_JOBS_WAITING.track_inprogress():
                slot_id = slots.acquire(should_stop)
            if slot_id is None:
                return False
            TEAM_DELETE_PERSONS_SLOT_WAIT_SECONDS.observe(time.monotonic() - wait_started)
            with slots.hold(slot_id):
                resp = client.delete_persons_batch_for_team(
                    DeletePersonsBatchForTeamRequest(team_id=team_id, batch_size=TEAM_DELETE_PERSONS_BATCH_SIZE),
                    timeout=TEAM_DELETE_RPC_TIMEOUT_SECONDS,
                )
            if resp.deleted_count == 0:
                return True


def _delete_groups_for_teams(team_ids: list[int], should_stop: Callable[[], bool] | None = None) -> None:
    from posthog.personhog_client.client import personhog_call, require_personhog_client
    from posthog.personhog_client.proto import DeleteGroupsBatchForTeamRequest

    client = require_personhog_client()

    for team_id in team_ids:

        def _fn(tid: int = team_id) -> bool:
            while True:
                if should_stop is not None and should_stop():
                    return False
                resp = client.delete_groups_batch_for_team(
                    DeleteGroupsBatchForTeamRequest(team_id=tid, batch_size=10000),
                    timeout=TEAM_DELETE_RPC_TIMEOUT_SECONDS,
                )
                if resp.deleted_count == 0:
                    return True

        if not personhog_call("delete_groups_for_team", _fn):
            raise TeamPurgeStopped(f"The group purge of team {team_id} stopped before it finished")


def _delete_group_type_mappings_for_teams(team_ids: list[int], should_stop: Callable[[], bool] | None = None) -> None:
    from posthog.personhog_client.client import personhog_call, require_personhog_client
    from posthog.personhog_client.proto import DeleteGroupTypeMappingsBatchForTeamRequest

    client = require_personhog_client()

    for team_id in team_ids:

        def _fn(tid: int = team_id) -> bool:
            while True:
                if should_stop is not None and should_stop():
                    return False
                resp = client.delete_group_type_mappings_batch_for_team(
                    DeleteGroupTypeMappingsBatchForTeamRequest(team_id=tid, batch_size=10000),
                    timeout=TEAM_DELETE_RPC_TIMEOUT_SECONDS,
                )
                if resp.deleted_count == 0:
                    return True

        if not personhog_call("delete_group_type_mappings_for_team", _fn):
            raise TeamPurgeStopped(f"The group type mapping purge of team {team_id} stopped before it finished")


def _delete_cohort_members_for_teams(team_ids: list[int], cohort_ids: list[int]) -> None:
    """Delete CohortPeople rows for teams via personhog RPC.

    Routes per-team for consistent metrics.
    """
    from products.cohorts.backend.models.cohort import Cohort
    from products.cohorts.backend.models.util import delete_cohort_members_bulk

    for team_id in team_ids:
        team_cohort_ids = list(Cohort.objects.filter(team_id=team_id, id__in=cohort_ids).values_list("id", flat=True))
        if team_cohort_ids:
            delete_cohort_members_bulk(team_id, team_cohort_ids, timeout=TEAM_DELETE_RPC_TIMEOUT_SECONDS)


def _raw_delete_batch(queryset: Any, batch_size: int = 10000):
    """
    Deletes records in batches to avoid statement timeout on large tables.

    Note: For partitioned tables (like posthog_person_new), preserving filters
    like team_id ensures efficient single-partition deletes instead of scanning
    all partitions.

    Uses tuple IN clause (id, team_id) IN ((...), (...)) to ensure accurate
    deletion of specific record combinations rather than a Cartesian product.
    """
    from django.db import connections, router

    while True:
        # Get tuples of (id, team_id) to ensure accurate deletion
        batch_tuples = list(queryset.values_list("team_id", "id")[:batch_size])

        if not batch_tuples:
            break

        # Use raw SQL with tuple IN clause for accurate deletion
        # Format: DELETE FROM table WHERE (id, team_id) IN ((1, 1), (2, 1), ...)
        # Use db_for_write to ensure we get a writable connection (not read-only replica)
        db_alias = router.db_for_write(queryset.model)
        db_connection = connections[db_alias]
        with db_connection.cursor() as cursor:
            table_name = queryset.model._meta.db_table
            # Build tuple placeholders: (%s, %s), (%s, %s), ...
            tuple_placeholders = ",".join(["(%s, %s)"] * len(batch_tuples))
            # Flatten tuples for parameters: [id1, team_id1, id2, team_id2, ...]
            params = [item for tuple_pair in batch_tuples for item in tuple_pair]

            query = f'DELETE FROM "{table_name}" WHERE ("team_id", "id") IN ({tuple_placeholders})'
            cursor.execute(query, params)

        # If we got fewer records than batch_size, we're done
        if len(batch_tuples) < batch_size:
            break

        time.sleep(0.1)


def delete_team_records(team_ids: list[int], should_stop: Callable[[], bool] | None = None) -> None:
    """Delete the Team rows once their bulky child data has been removed.

    FOR UPDATE on the teams blocks concurrent FK-inserts to any child table during the
    cascade delete.
    """

    from posthog.models.team import Team

    from products.workflows.backend.facade.batch_jobs import delete_batch_jobs_for_teams

    # Here, not in the misc small tables step: a deletion already past that step when this
    # shipped would skip it, and the Team cascade no longer reaches these tables.
    _delete_retired_user_interviews_for_teams(team_ids)

    # A workflow that passed the small-tables step before these purges existed retries only this step, so they run
    # here too. Each purge finds nothing to delete once the small-tables step ran it.
    _delete_stack_frames_and_symbol_sets_for_teams(team_ids, should_stop=should_stop)
    _delete_event_definitions_for_teams(team_ids, should_stop=should_stop)

    with transaction_with_timeouts(TEAM_RECORDS_LOCK_TIMEOUT_MS, TEAM_RECORDS_STATEMENT_TIMEOUT_MS):
        # nosemgrep: hot-parent-row-select-for-update -- Team deletion must block concurrent child inserts.
        teams = list(Team.objects.select_for_update().filter(id__in=team_ids))
        for team in teams:
            queue_training_deletion(team.pk, "team")
        # The cascade skips batch jobs (DO_NOTHING), so delete them here, in the step a stuck deletion retries.
        delete_batch_jobs_for_teams(team_ids)
        Team.objects.filter(id__in=team_ids).delete()


def delete_project_record(project_id: int) -> None:
    from posthog.models.project import Project

    Project.objects.filter(id=project_id).delete()


def delete_organization_record(organization_id: str) -> None:
    from posthog.models.organization import Organization

    Organization.objects.filter(id=organization_id).delete()


can_enable_actor_on_events = False


# :TRICKY: Avoid overly eagerly checking whether the migration is complete.
# We instead cache negative responses for a minute and a positive one forever.
def actor_on_events_ready() -> bool:
    global can_enable_actor_on_events

    if can_enable_actor_on_events:
        return True
    can_enable_actor_on_events = _actor_on_events_ready()
    return can_enable_actor_on_events


@cache_for(timedelta(minutes=1))
def _actor_on_events_ready() -> bool:
    return is_async_migration_complete("0007_persons_and_groups_on_events_backfill")
