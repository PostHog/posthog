from dataclasses import dataclass, field
from typing import Literal

from products.warehouse_sources.sources.sdk import IncrementalField, incremental_field

# Qualtrics serves every brand from a datacenter-specific host; the API version is a path
# segment under it (`https://{datacenter}.qualtrics.com/API/v3`).
QUALTRICS_API_VERSION = "v3"
QUALTRICS_DEFAULT_DOMAIN_SUFFIX = ".qualtrics.com"

# How an endpoint reaches its rows.
#   "list"          — a brand-wide paginated collection under `result.elements`
#   "survey_query"  — the same collection shape, filtered per survey via a `surveyId` param
#   "survey_path"   — one un-paginated `result.elements` payload per survey, keyed in the path
#   "survey_export" — the async response-export pipeline (create job -> poll -> download zip)
#   "directory_path" — a paginated `result.elements` collection per XM Directory, keyed in the path
#   "group_path"    — a paginated `result.elements` collection per user group, keyed in the path
#   "distribution_path" — a paginated collection per distribution, reached through each survey's
#                         distribution list (surveys -> distributions -> rows)
#   "mailing_list_path" — a paginated collection per mailing list, reached through each directory's
#                         mailing list list (directories -> mailing lists -> rows)
FetchMode = Literal[
    "list",
    "survey_query",
    "survey_path",
    "survey_export",
    "directory_path",
    "group_path",
    "distribution_path",
    "mailing_list_path",
]


@dataclass(frozen=True)
class QualtricsParent:
    """The top-level collection a fan-out endpoint walks first."""

    path: str
    # Field holding the parent id in the parent collection's rows.
    id_field: str
    # Column the parent id is stamped into on each child row.
    column: str
    # Placeholder for the parent id in the child path.
    placeholder: str


SURVEY_PARENT = QualtricsParent(path="/surveys", id_field="id", column="surveyId", placeholder="survey_id")
DIRECTORY_PARENT = QualtricsParent(
    path="/directories", id_field="directoryId", column="directoryId", placeholder="directory_id"
)
GROUP_PARENT = QualtricsParent(path="/groups", id_field="id", column="groupId", placeholder="group_id")


@dataclass(frozen=True)
class QualtricsEndpointConfig:
    name: str
    # Path under `/API/{version}`. `{survey_id}`, `{directory_id}`, `{group_id}`,
    # `{distribution_id}` or `{mailing_list_id}` is substituted per parent.
    path: str
    primary_key: list[str]
    fetch_mode: FetchMode = "list"
    params: dict[str, str] = field(default_factory=dict)
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    # Stable creation-time field, never a `lastModified`-style column that would rewrite
    # partitions on every sync.
    partition_key: str | None = None

    @property
    def fans_out(self) -> bool:
        return self.fetch_mode != "list"

    @property
    def parent(self) -> QualtricsParent:
        if self.fetch_mode in ("directory_path", "mailing_list_path"):
            return DIRECTORY_PARENT
        if self.fetch_mode == "group_path":
            return GROUP_PARENT
        return SURVEY_PARENT


RECORDED_DATE_INCREMENTAL = incremental_field("recordedDate")

QUALTRICS_ENDPOINTS: dict[str, QualtricsEndpointConfig] = {
    "surveys": QualtricsEndpointConfig(
        name="surveys",
        path="/surveys",
        primary_key=["id"],
        # `lastModified` is returned but Qualtrics exposes no modified-since filter on the
        # collection, so a cursor here would still walk every page — full refresh only.
        partition_key="creationDate",
    ),
    "users": QualtricsEndpointConfig(
        name="users",
        path="/users",
        primary_key=["id"],
    ),
    "groups": QualtricsEndpointConfig(
        name="groups",
        path="/groups",
        primary_key=["id"],
    ),
    "divisions": QualtricsEndpointConfig(
        name="divisions",
        path="/divisions",
        primary_key=["divisionId"],
    ),
    "distributions": QualtricsEndpointConfig(
        name="distributions",
        path="/distributions",
        # Distributions are listed per survey, so the survey id is part of the row identity.
        primary_key=["surveyId", "id"],
        fetch_mode="survey_query",
    ),
    "survey_questions": QualtricsEndpointConfig(
        name="survey_questions",
        path="/survey-definitions/{survey_id}/questions",
        primary_key=["surveyId", "QuestionID"],
        fetch_mode="survey_path",
    ),
    "survey_responses": QualtricsEndpointConfig(
        name="survey_responses",
        path="/surveys/{survey_id}/export-responses",
        primary_key=["surveyId", "responseId"],
        fetch_mode="survey_export",
        # `startDate` on the export request filters server-side on `recordedDate`.
        incremental_fields=[RECORDED_DATE_INCREMENTAL],
        partition_key="recordedDate",
    ),
    # The XM Directory endpoints below have no modified-since filter, so they are full refresh.
    "directories": QualtricsEndpointConfig(
        name="directories",
        path="/directories",
        primary_key=["directoryId"],
        params={"includeCount": "true"},
    ),
    "directory_contacts": QualtricsEndpointConfig(
        name="directory_contacts",
        path="/directories/{directory_id}/contacts",
        primary_key=["directoryId", "contactId"],
        fetch_mode="directory_path",
    ),
    "mailing_lists": QualtricsEndpointConfig(
        name="mailing_lists",
        path="/directories/{directory_id}/mailinglists",
        primary_key=["directoryId", "mailingListId"],
        fetch_mode="directory_path",
        params={"includeCount": "true"},
    ),
    "distribution_history": QualtricsEndpointConfig(
        name="distribution_history",
        path="/distributions/{distribution_id}/history",
        primary_key=["distributionId", "contactId"],
        fetch_mode="distribution_path",
    ),
    "mailing_list_contacts": QualtricsEndpointConfig(
        name="mailing_list_contacts",
        path="/directories/{directory_id}/mailinglists/{mailing_list_id}/contacts",
        # A contact can be on many mailing lists, so the list is part of the row identity.
        primary_key=["directoryId", "mailingListId", "contactId"],
        fetch_mode="mailing_list_path",
    ),
    "group_members": QualtricsEndpointConfig(
        name="group_members",
        path="/groups/{group_id}/members",
        primary_key=["groupId", "id"],
        fetch_mode="group_path",
    ),
    "survey_versions": QualtricsEndpointConfig(
        name="survey_versions",
        path="/survey-definitions/{survey_id}/versions",
        primary_key=["surveyId", "versionID"],
        fetch_mode="survey_path",
        partition_key="creationDate",
    ),
}

ENDPOINTS = tuple(QUALTRICS_ENDPOINTS)

INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {
    name: config.incremental_fields for name, config in QUALTRICS_ENDPOINTS.items()
}

# Endpoint probed during per-schema credential validation. Fan-out endpoints have no reachable
# URL without a parent id, so they validate through their parent list instead.
VALIDATION_PATHS: dict[str, str] = {
    name: config.parent.path if config.fans_out else config.path for name, config in QUALTRICS_ENDPOINTS.items()
}
