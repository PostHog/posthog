import json
from uuid import UUID

from django.db import OperationalError, connections

from posthog.ingress.dispatch.database import bounded_statement_timeout, is_statement_timeout

MAX_RESUME_HISTORY_RUNS = 4096
MAX_RESUME_PARENT_LENGTH = 128
RESUME_HISTORY_TIMEOUT_MS = 1000


class GitHubApiResumeUnavailable(RuntimeError):
    pass


def _has_complete_acyclic_ancestry(lineage: dict[UUID, UUID | None]) -> bool:
    seen: set[UUID] = set()
    for run_id in lineage:
        current_id: UUID | None = run_id
        chain: set[UUID] = set()
        while current_id is not None and current_id not in seen:
            if current_id in chain or current_id not in lineage:
                return False
            chain.add(current_id)
            current_id = lineage[current_id]
        seen.update(chain)
    return True


def supports_github_api_resume(
    *, run_id: UUID, task_id: UUID, team_id: int, database: str, reserve_successor: bool = False
) -> bool:
    try:
        with bounded_statement_timeout(RESUME_HISTORY_TIMEOUT_MS, aliases=[database]):
            with connections[database].cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                    [f"tasks-resume-history:{team_id}"],
                )
                if cursor.fetchone() != (True,):
                    raise GitHubApiResumeUnavailable("Couldn't check run history. Try again.")
                cursor.execute(
                    """
                    WITH RECURSIVE reachable(run_id, session_id) AS (
                        VALUES (%s::uuid, NULL::uuid)
                        UNION
                        SELECT neighbor.run_id, neighbor.session_id
                        FROM reachable AS current
                        LEFT JOIN posthog_task_run AS current_run
                            ON current_run.id = current.run_id
                            AND current_run.task_id = %s AND current_run.team_id = %s
                        CROSS JOIN LATERAL (
                            SELECT replace(trim(both '{}' from replace(replace(
                                current_run.state ->> 'resume_from_run_id', 'urn:', ''
                            ), 'uuid:', '')), '-', '') AS parent_id
                        ) AS parent
                        CROSS JOIN LATERAL (
                            SELECT CASE WHEN parent.parent_id ~ '^[0-9a-fA-F]{32}$'
                                THEN parent.parent_id::uuid END AS run_id, NULL::uuid AS session_id
                            UNION ALL
                            SELECT NULL::uuid, current_run.active_task_session_id
                            UNION ALL
                            SELECT session_run.id, NULL::uuid
                            FROM posthog_task_run AS session_run
                            WHERE session_run.active_task_session_id = current.session_id
                                AND session_run.task_id = %s AND session_run.team_id = %s
                        ) AS neighbor
                        WHERE neighbor.run_id IS NOT NULL OR neighbor.session_id IS NOT NULL
                    ), bounded AS (
                        SELECT * FROM reachable LIMIT %s
                    )
                    SELECT bounded.run_id, left((run.state -> 'resume_from_run_id')::text, %s),
                        run.github_api_read_access IS NOT NULL OR run.id IS NULL
                        OR coalesce(length((run.state -> 'resume_from_run_id')::text) > %s, false)
                    FROM bounded
                    LEFT JOIN posthog_task_run AS run
                        ON run.id = bounded.run_id AND run.task_id = %s AND run.team_id = %s
                    WHERE bounded.run_id IS NOT NULL
                    LIMIT %s
                    """,
                    [
                        run_id,
                        task_id,
                        team_id,
                        task_id,
                        team_id,
                        2 * MAX_RESUME_HISTORY_RUNS + 1,
                        MAX_RESUME_PARENT_LENGTH,
                        MAX_RESUME_PARENT_LENGTH,
                        task_id,
                        team_id,
                        MAX_RESUME_HISTORY_RUNS + 1,
                    ],
                )
                rows = cursor.fetchall()
    except OperationalError as error:
        if is_statement_timeout(error):
            raise GitHubApiResumeUnavailable("Couldn't check run history. Try again.") from error
        raise
    if len(rows) + reserve_successor > MAX_RESUME_HISTORY_RUNS:
        return False
    lineage: dict[UUID, UUID | None] = {}
    for current_id, parent, blocked in rows:
        if blocked:
            return False
        parent_id = json.loads(parent) if parent is not None else None
        if parent_id is not None and not isinstance(parent_id, str):
            return False
        try:
            lineage[current_id] = UUID(parent_id) if parent_id is not None else None
        except ValueError:
            return False
    return run_id in lineage and _has_complete_acyclic_ancestry(lineage)
