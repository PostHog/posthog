from dataclasses import field
from datetime import datetime
from typing import Literal
from uuid import UUID

from django.db import models

from posthog.constants import UserType
from posthog.dataclasses import frozen

from products.ai_observability.backend.offline_evaluation_service import OfflineEvaluationValidationError
from products.ai_observability.backend.offline_evaluation_types import JSONValue, ResultValue
from products.ai_observability.backend.read_pagination import CursorPage

MAX_READ_SCORER_VERSIONS = 20
MAX_RESULT_CELL_ITEMS = 50


class OfflineHistoryBreakdown(models.TextChoices):
    MODEL = "model_version", "Model"
    PROMPT = "prompt_version", "Prompt version"
    APPLICATION = "application_version", "Application version"
    SUITE = "suite_key", "Suite"
    SOURCE = "run_source", "Run source"


@frozen
class OfflineReadQuery:
    breakdown: OfflineHistoryBreakdown | None = None
    limit: int = 50
    cursor: str | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    search: str | None = None
    run_source: str | None = None
    created_by: int | None = None
    created_by_is_null: bool = False
    run_source_is_null: bool = False
    statuses: tuple[str, ...] | None = None
    suite_key: str | None = None
    dataset_source: str | None = None
    dataset_identifier: str | None = None
    dataset_revision_identifier: str | None = None
    application_version: str | None = None
    model_version: str | None = None
    prompt_version: str | None = None
    scorer_definition_id: UUID | None = None
    scorer_version_ids: tuple[UUID, ...] = ()
    tags: tuple[str, ...] = ()
    tag_match: Literal["any", "all"] = "any"

    def __post_init__(self) -> None:
        if self.created_by is not None and self.created_by_is_null:
            raise OfflineEvaluationValidationError("created_by", "Choose an author or no author, not both.")
        if not 1 <= self.limit <= 100:
            raise OfflineEvaluationValidationError("limit", "Use a page size between 1 and 100.")
        if len(self.scorer_version_ids) > MAX_READ_SCORER_VERSIONS or len(set(self.scorer_version_ids)) != len(
            self.scorer_version_ids
        ):
            raise OfflineEvaluationValidationError(
                "scorer_version_ids", f"Select at most {MAX_READ_SCORER_VERSIONS} distinct scorer versions."
            )
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise OfflineEvaluationValidationError("date_to", "The end time must not precede the start time.")


@frozen
class OfflineResultCellQuery:
    item_ids: tuple[UUID, ...]
    scorer_version_ids: tuple[UUID, ...]

    def __post_init__(self) -> None:
        for name, values, limit in (
            ("item_ids", self.item_ids, MAX_RESULT_CELL_ITEMS),
            ("scorer_version_ids", self.scorer_version_ids, MAX_READ_SCORER_VERSIONS),
        ):
            if not 1 <= len(values) <= limit or len(set(values)) != len(values):
                raise OfflineEvaluationValidationError(name, f"Select between 1 and {limit} distinct UUIDs.")


@frozen
class OfflineExperimentAuthor:
    type: UserType
    id: int
    uuid: UUID
    distinct_id: str | None
    first_name: str
    last_name: str
    email: str
    is_email_verified: bool | None
    hedgehog_config: dict[str, JSONValue] | None
    role_at_organization: str | None


@frozen
class ExperimentScoreSource:
    version_id: UUID
    version: int
    successful_items: int
    value: float | None


@frozen
class ExperimentScoreInput:
    alias: str
    statistic: str
    version_policy: str
    status: str
    value: float | None
    sources: list[ExperimentScoreSource]


@frozen
class ExperimentScore:
    definition_id: UUID
    kind: str
    config: dict[str, JSONValue]
    scorer_version_id: UUID
    version: int
    name: str
    status: str
    value: ResultValue | None
    passed: bool | None
    inputs: list[ExperimentScoreInput]


@frozen
class OfflineExperimentRead:
    experiment_score: ExperimentScore | None = None
    suite_has_score: bool | None = None
    updated_at: datetime | None = None
    closed_item_count: int | None = None
    tags: tuple[str, ...] = ()
    created_by: OfflineExperimentAuthor | None = None
    id: UUID
    name: str
    run_source: str | None
    status: str
    started_at: datetime
    created_at: datetime
    finished_at: datetime | None
    expected_item_count: int | None
    expected_result_count: int | None
    accepted_item_count: int
    visible_result_count: int | None
    visible_scorer_definition_count: int | None
    visible_scorer_version_count: int | None
    result_count_scope: Literal["authorized", "unavailable"]
    suite_key: str | None
    dataset_source: str | None
    dataset_identifier: str | None
    dataset_revision_identifier: str | None
    dataset_revision_id: UUID | None
    application_version: str | None
    model_version: str | None
    prompt_version: str | None


@frozen
class OfflineScorerVersionRead:
    calculation: str = "reported"
    composition: dict[str, JSONValue] | None = None
    id: UUID
    definition_id: UUID
    version: int
    kind: str
    name: str
    short_name: str
    description: str
    archived: bool
    config: dict[str, JSONValue]


@frozen
class OfflineResultRead:
    is_stale: bool
    revision: int = 0
    score_updated_at: datetime | None = None
    input_result_ids: list[UUID] | None = None
    id: UUID
    item_id: UUID
    scorer: OfflineScorerVersionRead
    status: str
    value: ResultValue | None
    error_code: str | None
    evaluator_trace_id: str | None
    evaluated_at: datetime | None
    accepted_at: datetime
    payload_state: str
    payload_expires_at: datetime | None


@frozen
class OfflineResultCells:
    scorer_versions: list[OfflineScorerVersionRead]
    results: list[OfflineResultRead]


@frozen
class OfflineItemRead:
    revision: int = 0
    content_updated_at: datetime | None = None
    model_version: str | None = None
    id: UUID
    experiment_id: UUID
    case_key: str | None
    trial: str | None
    dataset_item_identifier: str | None
    dataset_item_version_identifier: str | None
    dataset_item_version_id: UUID | None
    application_trace_id: str | None
    accepted_at: datetime
    payload_state: str
    payload_expires_at: datetime | None
    results: list[OfflineResultRead] = field(default_factory=list)


@frozen
class OfflineItemPage(CursorPage[OfflineItemRead]):
    scorer_versions: list[OfflineScorerVersionRead]


@frozen
class OfflinePayloadRead:
    revision: int = 0
    deleted_at: datetime | None = None
    id: UUID
    payload_state: str
    payload_expires_at: datetime | None
    available: bool
    data: dict[str, JSONValue] | None = field(repr=False)


@frozen
class OfflineStatusCounts:
    ok: int
    error: int
    skipped: int
    not_applicable: int


@frozen
class OfflineCategorySummary:
    key: str
    label: str
    count: int
    rate: float | None


@frozen
class OfflineScorerSummary:
    not_requested_count: int = 0
    scorer: OfflineScorerVersionRead
    observed_item_count: int
    result_count: int
    status_counts: OfflineStatusCounts
    missing_result_count: int
    distinct_case_count: int
    items_with_case_key_count: int
    items_without_case_key_count: int
    trial_item_count: int
    distinct_trial_count: int
    mean: float | None
    true_count: int | None
    false_count: int | None
    true_rate: float | None
    pass_count: int | None
    fail_count: int | None
    pass_rate: float | None
    categories: list[OfflineCategorySummary]


@frozen
class OfflineHistoryPoint:
    experiment: OfflineExperimentRead
    summary: OfflineScorerSummary | None
    breakdown_value: str | None = None
