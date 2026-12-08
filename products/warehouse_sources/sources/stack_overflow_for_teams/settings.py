from dataclasses import dataclass, field
from typing import Optional

from products.warehouse_sources.sources.sdk import DependentEndpointConfig, IncrementalField

# Every v3 list endpoint (except Answers, whose fan-out page size is set independently in
# fanout.py) caps `pageSize` at 100 - always request the max to minimise round trips.
PAGE_SIZE = 100


@dataclass(frozen=False)
class StackOverflowForTeamsEndpointConfig:
    name: str
    path: str  # Path under /v3/teams/{team}, e.g. "/questions"
    # `sort`/`order` values valid for this endpoint's list action (per the v3 OpenAPI spec -
    # each resource has its own sort enum). Passed explicitly on every request so pagination
    # sees a stable order even though every endpoint here is full refresh.
    sort: Optional[str]
    order: Optional[str]
    # Stable creation-time field to partition by. None when the resource has no reliable
    # creation date (Users).
    partition_key: Optional[str] = "creationDate"
    primary_keys: list[str] = field(default_factory=lambda: ["id"])
    should_sync_default: bool = True
    page_size: int = PAGE_SIZE
    fanout: DependentEndpointConfig | None = None
    # The comments, subject-matter-experts and tag-watchers endpoints take no paging params and return their
    # whole result in one body: a bare array, or a single object.
    single_page: bool = False
    # No v3 list endpoint has a confirmed server-side timestamp filter (see INCREMENTAL_FIELDS
    # below), so every endpoint stays full refresh; these satisfy the fan-out helper's endpoint
    # protocol without advertising an incremental field.
    incremental_fields: list[IncrementalField] = field(default_factory=list)
    default_incremental_field: str | None = None


STACK_OVERFLOW_FOR_TEAMS_ENDPOINTS: dict[str, StackOverflowForTeamsEndpointConfig] = {
    "Questions": StackOverflowForTeamsEndpointConfig(
        name="Questions",
        path="/questions",
        sort="creation",
        order="asc",
    ),
    "Answers": StackOverflowForTeamsEndpointConfig(
        name="Answers",
        path="/questions/{questionId}/answers",
        sort="creation",
        order="asc",
        # AnswerSummaryResponseModel already carries `questionId` on every row, but the answer
        # `id` is only documented as unique within its question, and this table aggregates
        # answers fanned out across every question - keep the parent id in the key defensively.
        primary_keys=["id", "questionId"],
        fanout=DependentEndpointConfig(
            parent_name="Questions",
            resolve_param="questionId",
            resolve_field="id",
            # The answers response already includes `questionId` natively, so no parent fields
            # need to be injected.
            include_from_parent=[],
            # Keep the parent (Questions) traversal in a stable order while fanning out.
            parent_params={"sort": "creation", "order": "asc"},
        ),
    ),
    "Articles": StackOverflowForTeamsEndpointConfig(
        name="Articles",
        path="/articles",
        sort="creation",
        order="asc",
    ),
    "Tags": StackOverflowForTeamsEndpointConfig(
        name="Tags",
        path="/tags",
        # TagsSortParameter uses "creationDate", not "creation".
        sort="creationDate",
        order="asc",
    ),
    "Users": StackOverflowForTeamsEndpointConfig(
        name="Users",
        path="/users",
        # UsersSortParameter documents only "reputation" - no creation-time sort is offered, so
        # ordering isn't guaranteed stable across pages; the users table is typically small
        # enough that this doesn't matter in practice.
        sort="reputation",
        order="asc",
        partition_key=None,
    ),
    "Collections": StackOverflowForTeamsEndpointConfig(
        name="Collections",
        path="/collections",
        sort="creation",
        order="asc",
    ),
    "Communities": StackOverflowForTeamsEndpointConfig(
        name="Communities",
        path="/communities",
        # CommunitySortParameter offers only "name" and "size", and communities carry no
        # creation date.
        sort="name",
        order="asc",
        partition_key=None,
    ),
    "QuestionComments": StackOverflowForTeamsEndpointConfig(
        name="QuestionComments",
        path="/questions/{questionId}/comments",
        sort=None,
        order=None,
        primary_keys=["id", "questionId"],
        single_page=True,
        fanout=DependentEndpointConfig(
            parent_name="Questions",
            resolve_param="questionId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "questionId"},
            parent_params={"sort": "creation", "order": "asc"},
            # A question deleted between the listing and this fetch answers 404.
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "AnswerComments": StackOverflowForTeamsEndpointConfig(
        name="AnswerComments",
        path="/questions/{questionId}/answers/{answerId}/comments",
        sort=None,
        order=None,
        primary_keys=["id", "answerId"],
        single_page=True,
        # Answers is itself a fan-out of Questions, so this table walks Questions -> Answers ->
        # comments; `questionId` is bound from the Questions row the answer came from.
        fanout=DependentEndpointConfig(
            parent_name="Answers",
            resolve_param="answerId",
            resolve_field="id",
            include_from_parent=["id", "questionId"],
            parent_field_renames={"id": "answerId", "questionId": "questionId"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "TagSubjectMatterExperts": StackOverflowForTeamsEndpointConfig(
        name="TagSubjectMatterExperts",
        path="/tags/{tagId}/subject-matter-experts",
        sort=None,
        order=None,
        partition_key=None,
        # One row per expert of a tag: a user or a user group, whose ids can overlap.
        primary_keys=["tagId", "expertType", "id"],
        single_page=True,
        fanout=DependentEndpointConfig(
            parent_name="Tags",
            resolve_param="tagId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "tagId"},
            parent_params={"sort": "creationDate", "order": "asc"},
            # 404 means the tag has no experts, 422 that the team has the SME feature turned off.
            child_response_actions=[
                {"status_code": 404, "action": "ignore"},
                {"status_code": 422, "action": "ignore"},
            ],
        ),
    ),
    "UserGroups": StackOverflowForTeamsEndpointConfig(
        name="UserGroups",
        path="/user-groups",
        # UserGroupsSortParameter offers only "name" and "size", and user groups carry no
        # creation date. Each row embeds its members as `users`.
        sort="name",
        order="asc",
        partition_key=None,
    ),
    "ArticleComments": StackOverflowForTeamsEndpointConfig(
        name="ArticleComments",
        path="/articles/{articleId}/comments",
        sort=None,
        order=None,
        primary_keys=["id", "articleId"],
        single_page=True,
        fanout=DependentEndpointConfig(
            parent_name="Articles",
            resolve_param="articleId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "articleId"},
            parent_params={"sort": "creation", "order": "asc"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "TagWatchers": StackOverflowForTeamsEndpointConfig(
        name="TagWatchers",
        path="/tags/{tagId}/tag-watchers",
        sort=None,
        order=None,
        partition_key=None,
        # One row per user watching a tag.
        primary_keys=["tagId", "id"],
        single_page=True,
        fanout=DependentEndpointConfig(
            parent_name="Tags",
            resolve_param="tagId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "tagId"},
            parent_params={"sort": "creationDate", "order": "asc"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
    "LinkedQuestions": StackOverflowForTeamsEndpointConfig(
        name="LinkedQuestions",
        path="/questions/{questionId}/linked",
        sort="creation",
        order="asc",
        # `id` is the linked question, `questionId` the question that links to it.
        primary_keys=["id", "questionId"],
        # Questions carry no count of their links, so this sends one request for every question.
        should_sync_default=False,
        fanout=DependentEndpointConfig(
            parent_name="Questions",
            resolve_param="questionId",
            resolve_field="id",
            include_from_parent=["id"],
            parent_field_renames={"id": "questionId"},
            parent_params={"sort": "creation", "order": "asc"},
            child_params={"sort": "creation", "order": "asc"},
            child_response_actions=[{"status_code": 404, "action": "ignore"}],
        ),
    ),
}

ENDPOINTS = tuple(STACK_OVERFLOW_FOR_TEAMS_ENDPOINTS.keys())

# The v3 API documents `from`/`to` date-time filters on Questions/Articles/Collections, but
# doesn't specify which field they filter against, and it can't be confirmed against a live
# team without a customer PAT - so every endpoint ships full refresh for now. Revisit once the
# filter semantics are verified against a real team.
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {name: [] for name in ENDPOINTS}
