"""The newest snapshot row of one pull request, shared by the per-PR queries."""

from collections.abc import Sequence
from typing import Any

from posthog.hogql import ast

from products.engineering_analytics.backend.facade.contracts import NotFoundError
from products.engineering_analytics.backend.logic.queries._curated import CuratedGitHubSource

# Duplicate snapshot rows of one PR share created_at, so updated_at picks the freshest row.
# created_at stays the secondary key because updated_at can be NULL on a malformed snapshot.
_TAIL = """
    FROM __PR_SOURCE__ AS pr
    WHERE number = {pr_number} AND repo_owner = {repo_owner} AND repo_name = {repo_name}
    ORDER BY updated_at DESC, created_at DESC
    LIMIT 1
"""


def read_pr_header(
    curated: CuratedGitHubSource, columns: str, *, query_type: str, pr_number: int, repo_owner: str, repo_name: str
) -> Sequence[Any]:
    """``columns`` of the PR's newest snapshot row. Raises NotFoundError when the source has no such PR."""
    response = curated.run(
        f"SELECT {columns}\n{_TAIL}".replace("__PR_SOURCE__", curated.pr_source()),
        query_type=query_type,
        placeholders={
            "pr_number": ast.Constant(value=pr_number),
            "repo_owner": ast.Constant(value=repo_owner),
            "repo_name": ast.Constant(value=repo_name),
        },
    )
    if not response.results:
        raise NotFoundError("Pull request not found")
    return response.results[0]
