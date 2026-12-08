from dataclasses import field

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField, ResponseAction, frozen

# CodeScene's list endpoints take a generic `filter` expression but no server-side timestamp
# filter, so every endpoint here is full refresh only.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {}


@frozen
class CodesceneEndpointConfig:
    name: str
    path: str
    # Key holding the row array in the response body (e.g. `{"projects": [...], "max_pages": 3}`).
    # `None` for an endpoint that returns a bare array with no envelope.
    data_selector: str | None
    primary_key: str | list[str] = "id"
    page_size: int = 100
    # The endpoints differ in what they page on: most take `page` + `page_size` and report
    # `max_pages`, `analyses` and `delta-analyses` page on `page` alone, and `author-statistics`,
    # `branch-statistics` and `commit-activity` return the whole collection in a single
    # unpaginated response.
    paginated: bool = True
    page_size_param: str | None = "page_size"
    fanout: DependentEndpointConfig | None = None
    # For rows that carry no documented id: the column that gets a hash of the row's content,
    # which then serves as the row's key.
    row_key_column: str | None = None
    # No endpoint here has a documented server-side timestamp filter, so every stream is full
    # refresh; these stay empty but satisfy the fan-out helper's endpoint protocol.
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    default_incremental_field: str | None = None


# Without `from`, the outcome endpoints return only the previous month, so each full refresh
# would drop older rows. Request from a fixed early date to get the full history.
OUTCOMES_START_DATE = "2015-01-01"

# Only CodeScene on-prem serves the language experience endpoint; CodeScene Cloud answers 404.
_IGNORE_CHILD_404: list[ResponseAction] = [{"status_code": 404, "action": "ignore"}]

CODESCENE_ENDPOINTS: dict[str, CodesceneEndpointConfig] = {
    "Projects": CodesceneEndpointConfig(
        name="Projects",
        path="/projects",
        data_selector="projects",
        primary_key="id",
    ),
    "Files": CodesceneEndpointConfig(
        name="Files",
        path="/projects/{project_id}/analyses/latest/files",
        data_selector="files",
        primary_key=["project_id", "name"],
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "Components": CodesceneEndpointConfig(
        name="Components",
        path="/projects/{project_id}/analyses/latest/components",
        data_selector="components",
        primary_key=["project_id", "name"],
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "Analyses": CodesceneEndpointConfig(
        name="Analyses",
        path="/projects/{project_id}/analyses",
        data_selector="analyses",
        primary_key=["project_id", "id"],
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "Issues": CodesceneEndpointConfig(
        name="Issues",
        path="/projects/{project_id}/analyses/latest/issues",
        data_selector="issues",
        primary_key=["project_id", "id"],
        page_size=200,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "TechnicalDebt": CodesceneEndpointConfig(
        name="TechnicalDebt",
        path="/projects/{project_id}/analyses/latest/technical-debt",
        data_selector="result",
        primary_key=["project_id", "file_name"],
        page_size=200,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
            # Without this the endpoint returns the friction summary rather than the
            # per-file refactoring targets.
            child_params={"refactoring_targets": "true"},
        ),
    ),
    "AuthorStatistics": CodesceneEndpointConfig(
        name="AuthorStatistics",
        path="/projects/{project_id}/analyses/latest/author-statistics",
        data_selector=None,
        primary_key=["project_id", "author"],
        paginated=False,
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "Commits": CodesceneEndpointConfig(
        name="Commits",
        path="/projects/{project_id}/analyses/latest/commits",
        data_selector="commits",
        # A project can span several repositories, so a commit hash is only unique per repository.
        primary_key=["project_id", "repository", "rev"],
        page_size=200,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "CommitActivity": CodesceneEndpointConfig(
        name="CommitActivity",
        path="/projects/{project_id}/analyses/latest/commit-activity",
        data_selector="commit_activity_trend",
        primary_key=["project_id", "date"],
        paginated=False,
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "BranchStatistics": CodesceneEndpointConfig(
        name="BranchStatistics",
        path="/projects/{project_id}/analyses/latest/branch-statistics",
        data_selector=None,
        primary_key=["project_id", "repository_name", "branch"],
        paginated=False,
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "DeltaAnalyses": CodesceneEndpointConfig(
        name="DeltaAnalyses",
        path="/projects/{project_id}/delta-analyses",
        data_selector="delta_analyses",
        primary_key=["project_id", "id"],
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
        ),
    ),
    "ActiveAuthors": CodesceneEndpointConfig(
        name="ActiveAuthors",
        path="/active-authors",
        data_selector="active_authors",
        # Authors are listed across all projects by name, with no separate id.
        primary_key="author",
    ),
    "LanguageExperience": CodesceneEndpointConfig(
        name="LanguageExperience",
        path="/projects/{project_id}/analyses/latest/experience/languages",
        data_selector=None,
        primary_key=["project_id", "author"],
        paginated=False,
        page_size_param=None,
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
            child_response_actions=_IGNORE_CHILD_404,
        ),
    ),
    "CoverageGateOutcomes": CodesceneEndpointConfig(
        name="CoverageGateOutcomes",
        path="/code-coverage/projects/{project_id}/gate-results/outcomes",
        data_selector="outcomes",
        primary_key=["project_id", "outcome_key"],
        page_size_param="page-size",
        row_key_column="outcome_key",
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
            child_params={"from": OUTCOMES_START_DATE},
        ),
    ),
    "PrSafeguardOutcomes": CodesceneEndpointConfig(
        name="PrSafeguardOutcomes",
        path="/code-health/projects/{project_id}/safeguards/pr/outcomes",
        data_selector="outcomes",
        primary_key=["project_id", "outcome_key"],
        page_size_param="page-size",
        row_key_column="outcome_key",
        fanout=DependentEndpointConfig(
            parent_name="Projects",
            resolve_param="project_id",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "project_id"},
            child_params={"from": OUTCOMES_START_DATE},
        ),
    ),
}

ENDPOINTS = tuple(CODESCENE_ENDPOINTS)
