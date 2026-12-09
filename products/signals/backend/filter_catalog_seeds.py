from pydantic import JsonValue

from posthog.dataclasses import frozen

from products.signals.backend.enums import SignalSourceProduct, SignalSourceType
from products.signals.backend.filter_catalog import SignalFilterSourceDefinition
from products.signals.backend.filter_catalog_schema import CatalogFieldType


@frozen
class CatalogSeed:
    source_product: str
    source_type: str
    adapter_kind: SignalFilterSourceDefinition.AdapterKind
    initial_rollout_state: SignalFilterSourceDefinition.RolloutState
    bundle: dict[str, JsonValue]
    initial_filter_query_eligible: bool = False


def _field(name: str, field_type: CatalogFieldType, description: str, binding: JsonValue) -> JsonValue:
    return {
        "name": name,
        "type": field_type,
        "description": description,
        "binding": binding,
        "missing_value": "empty_array" if field_type.startswith("array<") else "null",
        "malformed_value": "error",
    }


def _json_path(column: str, key: str) -> JsonValue:
    return {"kind": "json_path", "column": column, "path": [key]}


def _json_array_map(column: str, key: str) -> JsonValue:
    return {"kind": "json_array_map", "column": column, "array_path": [], "value_path": [key]}


# Bindings follow the issue rows of the Linear warehouse import, which stores nested
# objects as JSON strings (products/warehouse_sources/sources/linear/queries.py).
LINEAR_ISSUE_SEED = CatalogSeed(
    source_product=SignalSourceProduct.LINEAR,
    source_type=SignalSourceType.ISSUE,
    adapter_kind=SignalFilterSourceDefinition.AdapterKind.WAREHOUSE,
    initial_rollout_state=SignalFilterSourceDefinition.RolloutState.INTERNAL,
    bundle={
        "schema_version": 1,
        "fields": [
            _field("team_id", "string", "ID of the Linear team the issue belongs to.", _json_path("team", "id")),
            _field(
                "project_id",
                "string",
                "ID of the issue's project. Null when the issue has no project.",
                _json_path("project", "id"),
            ),
            _field(
                "project_name",
                "string",
                "Name of the issue's project. Null when the issue has no project.",
                _json_path("project", "name"),
            ),
            _field(
                "assignee_id",
                "string",
                "ID of the user assigned to the issue. Null when the issue is unassigned.",
                _json_path("assignee", "id"),
            ),
            _field(
                "state_type",
                "string",
                "Type of the issue's workflow state: triage, backlog, unstarted or started. "
                "Completed and canceled issues never become signals.",
                _json_path("state", "type"),
            ),
            _field(
                "label_names",
                "array<string>",
                "Names of the issue's labels. Empty when the issue has no labels.",
                {"kind": "json_array_map", "column": "labels", "array_path": ["nodes"], "value_path": ["name"]},
            ),
            _field(
                "priority",
                "integer",
                "Priority of the issue: 0 is no priority, 1 is urgent, 2 is high, 3 is normal and 4 is low.",
                {"kind": "column", "column": "priority"},
            ),
        ],
        "starter_expressions": [
            "assignee_id IS NULL",
            "priority IN (1, 2)",
            "state_type IN ('triage', 'unstarted')",
            "NOT has(label_names, 'internal')",
        ],
        "provenance": {"origin": "manual"},
    },
)


# Each repository imports to its own table, and a field whose column a table lacks fails that table's
# filter. So bind only to keys that every GitHub API version returns: version 2026-03-10 removed `assignee`.
GITHUB_ISSUE_SEED = CatalogSeed(
    source_product=SignalSourceProduct.GITHUB,
    source_type=SignalSourceType.ISSUE,
    adapter_kind=SignalFilterSourceDefinition.AdapterKind.WAREHOUSE,
    initial_rollout_state=SignalFilterSourceDefinition.RolloutState.INTERNAL,
    initial_filter_query_eligible=True,
    bundle={
        "schema_version": 1,
        "fields": [
            _field(
                "label_names",
                "array<string>",
                "Names of the issue's labels. Empty when the issue has no labels.",
                _json_array_map("labels", "name"),
            ),
            _field(
                "assignee_logins",
                "array<string>",
                "GitHub usernames of the people assigned to the issue. Empty when the issue is unassigned.",
                _json_array_map("assignees", "login"),
            ),
            _field(
                "author_login",
                "string",
                "GitHub username of the person who opened the issue. Bot accounts end in [bot].",
                _json_path("user", "login"),
            ),
            _field(
                "author_association",
                "string",
                "The author's relationship to the repository: OWNER, MEMBER, COLLABORATOR, CONTRIBUTOR, "
                "FIRST_TIME_CONTRIBUTOR, FIRST_TIMER or NONE.",
                {"kind": "column", "column": "author_association"},
            ),
            _field(
                "issue_type",
                "string",
                "Name of the issue's type, such as Bug or Feature. Null when the issue has no type.",
                _json_path("type", "name"),
            ),
            _field(
                "milestone_title",
                "string",
                "Title of the issue's milestone. Null when the issue has no milestone.",
                _json_path("milestone", "title"),
            ),
        ],
        "starter_expressions": [
            "has(label_names, 'bug')",
            "NOT has(label_names, 'wontfix')",
            "issue_type = 'Bug'",
            "author_association NOT IN ('OWNER', 'MEMBER', 'COLLABORATOR')",
        ],
        "provenance": {"origin": "manual"},
    },
)

SENTRY_ISSUE_SEED = CatalogSeed(
    source_product=SignalSourceProduct.SENTRY,
    source_type=SignalSourceType.ISSUE,
    adapter_kind=SignalFilterSourceDefinition.AdapterKind.WAREHOUSE,
    initial_rollout_state=SignalFilterSourceDefinition.RolloutState.INTERNAL,
    initial_filter_query_eligible=True,
    bundle={
        "schema_version": 1,
        "fields": [
            _field(
                "project_slug",
                "string",
                "Slug of the Sentry project the issue belongs to, as in the project's URL.",
                _json_path("project", "slug"),
            ),
            _field(
                "project_id",
                "string",
                "ID of the Sentry project the issue belongs to.",
                _json_path("project", "id"),
            ),
            _field(
                "level",
                "string",
                "Severity level of the issue: fatal, error, warning, info or debug.",
                {"kind": "column", "column": "level"},
            ),
            # Sentry sends the event count as a JSON string, so a root path reads it as an integer.
            _field(
                "event_count",
                "integer",
                "Number of events in the issue.",
                {"kind": "json_path", "column": "count", "path": []},
            ),
            _field(
                "user_count",
                "integer",
                "Number of distinct users the issue affected.",
                {"kind": "column", "column": "user_count"},
            ),
        ],
        "starter_expressions": [
            "project_slug IN ('web', 'api')",
            "event_count >= 5",
            "user_count >= 2",
            "level IN ('fatal', 'error')",
        ],
        "provenance": {"origin": "manual"},
    },
)

CATALOG_SEEDS: tuple[CatalogSeed, ...] = (LINEAR_ISSUE_SEED, GITHUB_ISSUE_SEED, SENTRY_ISSUE_SEED)
