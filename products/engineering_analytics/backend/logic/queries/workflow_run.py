"""One workflow run by id, at its latest attempt.

Raises NotFoundError when the source holds no such run, and ValueError when the id names more than one
run and ``ci_engine`` does not pick one.
"""

from posthog.hogql import ast

from products.engineering_analytics.backend.facade.contracts import CIEngine, NotFoundError, WorkflowRunDetail
from products.engineering_analytics.backend.logic.queries._curated import CuratedGitHubSource
from products.engineering_analytics.backend.logic.queries._run_detail import RUN_DETAIL_SELECT, to_run_detail

_SELECT = f"""{RUN_DETAIL_SELECT}
    AND id = {{run_id}} AND ({{ci_engine}} IS NULL OR ci_engine = {{ci_engine}})
    ORDER BY run_attempt DESC
    LIMIT 1 BY ci_engine, native_workflow_run_id
    LIMIT 2
"""


def query_workflow_run(
    *, curated: CuratedGitHubSource, run_id: int, ci_engine: CIEngine | None = None
) -> WorkflowRunDetail:
    response = curated.run(
        _SELECT.replace("__RUNS_SOURCE__", curated.run_source(live=True)),
        query_type="engineering_analytics.workflow_run",
        placeholders={
            "run_id": ast.Constant(value=run_id),
            "ci_engine": ast.Constant(value=ci_engine.value if ci_engine is not None else None),
        },
    )
    if not response.results:
        raise NotFoundError("Workflow run not found")
    identities = {(row[15], row[17]) for row in response.results}
    if len(identities) > 1:
        raise ValueError("Ambiguous run_id; specify ci_engine.")
    return to_run_detail(response.results[0])
