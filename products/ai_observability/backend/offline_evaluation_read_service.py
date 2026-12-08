from __future__ import annotations

import json
import hashlib
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime
from typing import TYPE_CHECKING, cast
from uuid import UUID

from django.db import connections
from django.db.models import Case, Count, Exists, F, OuterRef, Q, Value, When, prefetch_related_objects
from django.db.models.functions import Coalesce

from posthog.constants import UserType
from posthog.dataclasses import frozen

from products.ai_observability.backend.composite_scorers import CompositeScorers
from products.ai_observability.backend.experiment_scores import calculate_experiment_score
from products.ai_observability.backend.models.offline_evaluations import (
    OfflineEvaluationResult,
    OfflineEvaluationResultPayload,
    OfflineExperiment,
    OfflineExperimentItem,
    OfflineExperimentItemPayload,
    PayloadState,
)
from products.ai_observability.backend.models.score_definitions import (
    ExperimentScoreSuiteDefault,
    ScoreDefinition,
    ScoreDefinitionVersion,
)
from products.ai_observability.backend.offline_evaluation_read_types import (
    ExperimentScore,
    OfflineCategorySummary,
    OfflineExperimentAuthor,
    OfflineExperimentRead,
    OfflineHistoryBreakdown,
    OfflineHistoryPoint,
    OfflineItemPage,
    OfflineItemRead,
    OfflinePayloadRead,
    OfflineReadQuery,
    OfflineResultCellQuery,
    OfflineResultCells,
    OfflineResultRead,
    OfflineScorerSummary,
    OfflineScorerVersionRead,
    OfflineStatusCounts,
)
from products.ai_observability.backend.offline_evaluation_service import (
    OfflineEvaluationNotFound,
    OfflineEvaluationValidationError,
)
from products.ai_observability.backend.offline_evaluation_types import JSONValue
from products.ai_observability.backend.read_pagination import CursorPage, cursor_page, decode_cursor, encode_cursor
from products.ai_observability.backend.resource_tags import ResourceTags
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import ResourceType
from products.authorization.backend.presentation.querysets import filter_queryset

if TYPE_CHECKING:
    from typing import Annotated, TypedDict

    from django.db.models import QuerySet

    from django_stubs_ext import Annotations

    from products.access_control.backend.facade.user_access_control import UserAccessControl

    class _ItemAnnotations(TypedDict):
        resolved_model_version: str | None


@frozen
class _SummaryIdentity:
    experiment_id: UUID
    version_id: UUID
    breakdown_value: str = ""


@frozen
class _ItemCoverage:
    observed_item_count: int = 0
    distinct_case_count: int = 0
    items_with_case_key_count: int = 0
    items_without_case_key_count: int = 0
    trial_item_count: int = 0
    distinct_trial_count: int = 0


@frozen
class _Aggregate:
    count: int
    status_counts: OfflineStatusCounts
    mean: float | None
    true_count: int
    false_count: int
    pass_count: int | None
    coverage: _ItemCoverage
    categories: dict[str, int]


@frozen
class _ExperimentCounts:
    item_count: int = 0
    result_count: int = 0
    definition_count: int = 0
    version_count: int = 0


@frozen
class _TimePosition:
    started_at: datetime
    experiment_id: UUID
    version_id: UUID | None
    breakdown_value: str = ""


class OfflineEvaluationReadService:
    def __init__(self, *, team_id: int, user_access_control: UserAccessControl | None, can_read_scores: bool) -> None:
        self.team_id = team_id
        self._user_access_control = user_access_control
        self.can_read_scores = can_read_scores

    def _experiments(self) -> QuerySet[OfflineExperiment]:
        return OfflineExperiment.objects.for_team(self.team_id).select_related("created_by")

    @staticmethod
    def _model_expression(*, item_prefix: str = "") -> Coalesce:
        return Coalesce(F(f"{item_prefix}model_version"), F(f"{item_prefix}experiment__model_version"))

    def _items(self) -> QuerySet[Annotated[OfflineExperimentItem, Annotations[_ItemAnnotations]]]:
        return OfflineExperimentItem.objects.for_team(self.team_id).annotate(
            resolved_model_version=self._model_expression()
        )

    def _definitions(self) -> QuerySet[ScoreDefinition]:
        definitions = ScoreDefinition.objects.filter(team_id=self.team_id)
        if not self.can_read_scores:
            return definitions.none()
        if self._user_access_control is not None:
            definitions = filter_queryset(
                definitions,
                resource=Resource(type=ResourceType.LLM_ANALYTICS, project_id=self.team_id),
                subject=Subject(user_id=self._user_access_control.user.pk),
                include_all_if_admin=True,
            )
        return definitions

    def _versions(self) -> QuerySet[ScoreDefinitionVersion]:
        # nosemgrep: idor-lookup-without-user -- Versions inherit the authorized definitions' exact environment.
        return CompositeScorers.accessible_versions(self._definitions(), team_id=self.team_id)

    def _validate_scorer_selection(self, query: OfflineReadQuery) -> str | None:
        scope = None
        if query.scorer_definition_id is not None:
            scope = self._definitions().filter(id=query.scorer_definition_id).values_list("scope", flat=True).first()
            if scope is None:
                raise OfflineEvaluationNotFound
        if query.scorer_version_ids:
            versions = self._versions().filter(id__in=query.scorer_version_ids)
            if query.scorer_definition_id is not None:
                versions = versions.filter(definition_id=query.scorer_definition_id)
            if versions.count() != len(query.scorer_version_ids):
                raise OfflineEvaluationNotFound
        return scope

    def _results(
        self, query: OfflineReadQuery | None = None, *, model_version: str | None = None
    ) -> QuerySet[OfflineEvaluationResult]:
        results = OfflineEvaluationResult.objects.for_team(self.team_id).filter(scorer_version__in=self._versions())
        if query is not None:
            if query.scorer_definition_id is not None:
                results = results.filter(scorer_definition_id=query.scorer_definition_id)
            if query.scorer_version_ids:
                results = results.filter(scorer_version_id__in=query.scorer_version_ids)
        if model_version is not None:
            return results.alias(resolved_model_version=self._model_expression(item_prefix="item__")).filter(
                resolved_model_version=model_version
            )
        return results

    def _require_experiment(self, experiment_id: UUID) -> OfflineExperiment:
        experiment = self._experiments().filter(id=experiment_id).first()
        if experiment is None:
            raise OfflineEvaluationNotFound
        return experiment

    def _require_item(
        self, experiment_id: UUID, item_id: UUID
    ) -> Annotated[OfflineExperimentItem, Annotations[_ItemAnnotations]]:
        item = self._items().filter(experiment_id=experiment_id, id=item_id).first()
        if item is None:
            raise OfflineEvaluationNotFound
        return item

    def _filter_experiments(
        self, query: OfflineReadQuery, *, history: bool = False, experiment_scorer: bool = False
    ) -> QuerySet[OfflineExperiment]:
        experiments = ResourceTags.filter(self._experiments(), self.team_id, query.tags, query.tag_match)
        if query.date_from is not None:
            experiments = experiments.filter(started_at__gte=query.date_from)
        if query.date_to is not None:
            experiments = experiments.filter(started_at__lt=query.date_to)
        if query.search:
            experiments = experiments.filter(name__icontains=query.search)
        if query.created_by is not None:
            experiments = experiments.filter(created_by_id=query.created_by)
        if query.created_by_is_null:
            experiments = experiments.filter(created_by__isnull=True)
        if query.run_source_is_null:
            experiments = experiments.filter(run_source__isnull=True)
        elif query.run_source is not None:
            experiments = experiments.filter(run_source=query.run_source)
        if query.statuses is not None:
            experiments = experiments.filter(status__in=query.statuses)
        elif history:
            experiments = experiments.filter(status=OfflineExperiment.Status.COMPLETED)
        for field in (
            "suite_key",
            "dataset_source",
            "dataset_identifier",
            "dataset_revision_identifier",
            "application_version",
            "prompt_version",
        ):
            value = getattr(query, field)
            if value is not None:
                experiments = experiments.filter(**{field: value})
        if query.model_version is not None and (not history or experiment_scorer):
            experiments = experiments.filter(model_version=query.model_version)
        if experiment_scorer:
            versions = self._versions().filter(definition_id=query.scorer_definition_id)
            if query.scorer_version_ids:
                versions = versions.filter(id__in=query.scorer_version_ids)
            experiments = experiments.filter(experiment_scorer_version__in=versions)
        elif query.scorer_definition_id is not None or query.scorer_version_ids:
            matches = Q(Exists(self._results(query).filter(item__experiment_id=OuterRef("id"))))
            if query.scorer_definition_id is None:
                matches |= Q(experiment_scorer_version_id__in=query.scorer_version_ids)
            experiments = experiments.filter(matches)
        return experiments

    def _cursor_scope(self, query: OfflineReadQuery, scope: str) -> str:
        filters = asdict(query)
        filters.pop("cursor")
        filters.pop("limit")
        if query.breakdown is None:
            filters.pop("breakdown")
        content = json.dumps([self.team_id, self.can_read_scores, scope, filters], default=str, sort_keys=True)
        return hashlib.sha256(content.encode()).hexdigest()[:24]

    def _cursor(self, query: OfflineReadQuery, scope: str, size: int) -> list[str] | None:
        if query.cursor is None:
            return None
        try:
            parts = decode_cursor(query.cursor, size + 1)
        except ValueError as error:
            raise OfflineEvaluationValidationError("cursor", "Provide a valid continuation cursor.") from error
        if parts[0] != self._cursor_scope(query, scope):
            raise OfflineEvaluationValidationError("cursor", "This cursor does not match the requested filters.")
        return parts[1:]

    def _next_cursor(self, query: OfflineReadQuery, scope: str, values: list[str]) -> str:
        return encode_cursor([self._cursor_scope(query, scope), *values])

    def _uuid_cursor(self, query: OfflineReadQuery, scope: str) -> UUID | None:
        parts = self._cursor(query, scope, 1)
        try:
            return UUID(parts[0]) if parts is not None else None
        except ValueError as error:
            raise OfflineEvaluationValidationError("cursor", "Provide a valid continuation cursor.") from error

    def _time_cursor(self, query: OfflineReadQuery, scope: str, *, history: bool = False) -> _TimePosition | None:
        parts = self._cursor(query, scope, (4 if query.breakdown else 3) if history else 2)
        if parts is None:
            return None
        try:
            started_at = datetime.fromisoformat(parts[0])
            if started_at.tzinfo is None:
                raise ValueError
            return _TimePosition(
                started_at=started_at,
                experiment_id=UUID(parts[1]),
                version_id=UUID(parts[2]) if history else None,
                breakdown_value=parts[3] if history and query.breakdown else "",
            )
        except ValueError as error:
            raise OfflineEvaluationValidationError("cursor", "Provide a valid continuation cursor.") from error

    def _experiment_counts(self, experiment_ids: list[UUID]) -> dict[UUID, _ExperimentCounts]:
        if not experiment_ids:
            return {}
        if not self.can_read_scores:
            return {
                row["experiment_id"]: _ExperimentCounts(item_count=row["item_count"])
                for row in self._items()
                .filter(experiment_id__in=experiment_ids)
                .order_by()
                .values("experiment_id")
                .annotate(item_count=Count("id"))
            }
        results = (
            self._results()
            .filter(item__experiment_id__in=experiment_ids)
            .order_by()
            .annotate(experiment_id=F("item__experiment_id"))
            .values("experiment_id")
            .annotate(
                result_count=Count("id"),
                definition_count=Count("scorer_definition_id", distinct=True),
                version_count=Count("scorer_version_id", distinct=True),
            )
        )
        result_sql, params = results.query.sql_with_params()
        item_table = OfflineExperimentItem._meta.db_table
        sql = f"""
            WITH item_counts AS (
                SELECT experiment_id, count(*) AS item_count
                FROM {item_table}
                WHERE team_id = %s AND experiment_id = ANY(%s)
                GROUP BY experiment_id
            ), result_counts AS (
                {result_sql}
            )
            SELECT i.experiment_id, i.item_count, coalesce(r.result_count, 0),
                   coalesce(r.definition_count, 0), coalesce(r.version_count, 0)
            FROM item_counts i LEFT JOIN result_counts r USING (experiment_id)
        """
        with connections[results.db].cursor() as cursor:
            cursor.execute(sql, [self.team_id, experiment_ids, *params])
            return {
                row[0]: _ExperimentCounts(
                    item_count=row[1], result_count=row[2], definition_count=row[3], version_count=row[4]
                )
                for row in cursor.fetchall()
            }

    def _experiment_reads(self, experiments: list[OfflineExperiment]) -> list[OfflineExperimentRead]:
        prefetch_related_objects(experiments, ResourceTags.prefetch())
        ids = [experiment.id for experiment in experiments]
        visible_counts = self._experiment_counts(ids)
        scores = self._experiment_scores(experiments)
        output = []
        for experiment in experiments:
            counts = visible_counts.get(experiment.id, _ExperimentCounts())
            author = experiment.created_by
            output.append(
                OfflineExperimentRead(
                    experiment_score=scores.get(experiment.id),
                    tags=tuple(ResourceTags.names(experiment)),
                    created_by=OfflineExperimentAuthor(
                        type=UserType(author.type),
                        id=author.id,
                        uuid=author.uuid,
                        distinct_id=author.distinct_id,
                        first_name=author.first_name,
                        last_name=author.last_name,
                        email=author.email,
                        is_email_verified=author.is_email_verified,
                        hedgehog_config=deepcopy(author.hedgehog_config),
                        role_at_organization=author.role_at_organization,
                    )
                    if author is not None
                    else None,
                    id=experiment.id,
                    name=experiment.name,
                    run_source=experiment.run_source,
                    status=experiment.status,
                    started_at=experiment.started_at,
                    created_at=experiment.created_at,
                    finished_at=experiment.finished_at,
                    updated_at=experiment.updated_at,
                    closed_item_count=(
                        experiment.closed_item_count
                        if experiment.closed_item_count is not None
                        else counts.item_count
                        if experiment.finished_at
                        else None
                    ),
                    expected_item_count=experiment.expected_item_count,
                    expected_result_count=experiment.expected_result_count,
                    accepted_item_count=counts.item_count,
                    visible_result_count=counts.result_count if self.can_read_scores else None,
                    visible_scorer_definition_count=counts.definition_count if self.can_read_scores else None,
                    visible_scorer_version_count=counts.version_count if self.can_read_scores else None,
                    result_count_scope="authorized" if self.can_read_scores else "unavailable",
                    suite_key=experiment.suite_key,
                    dataset_source=experiment.dataset_source,
                    dataset_identifier=experiment.dataset_identifier,
                    dataset_revision_identifier=experiment.dataset_revision_identifier,
                    dataset_revision_id=experiment.dataset_revision_id,
                    application_version=experiment.application_version,
                    model_version=experiment.model_version,
                    prompt_version=experiment.prompt_version,
                )
            )
        return output

    def list_experiments(self, query: OfflineReadQuery) -> CursorPage[OfflineExperimentRead]:
        scope = self._validate_scorer_selection(query)
        experiments = self._filter_experiments(query, experiment_scorer=scope == ScoreDefinition.Scope.EXPERIMENT)
        return self._experiment_page(query, experiments, "experiments")

    def _experiment_page(
        self, query: OfflineReadQuery, experiments: QuerySet[OfflineExperiment], scope: str
    ) -> CursorPage[OfflineExperimentRead]:
        count = experiments.count()
        position = self._time_cursor(query, scope)
        if position is not None:
            experiments = experiments.filter(
                Q(started_at__lt=position.started_at) | Q(started_at=position.started_at, id__gt=position.experiment_id)
            )
        rows = list(experiments.order_by("-started_at", "id")[: query.limit + 1])
        page = cursor_page(
            rows,
            count=count,
            limit=query.limit,
            cursor_for=lambda experiment: self._next_cursor(
                query, scope, [experiment.started_at.isoformat(), str(experiment.id)]
            ),
        )
        return CursorPage(count=page.count, next_cursor=page.next_cursor, results=self._experiment_reads(page.results))

    def get_experiment(self, experiment_id: UUID) -> OfflineExperimentRead:
        run = self._experiment_reads([self._require_experiment(experiment_id)])[0]
        if run.suite_key and self.can_read_scores:
            has_default = (
                ExperimentScoreSuiteDefault.objects.for_team(self.team_id)
                .filter(
                    suite_key=run.suite_key,
                    scorer_version__definition__archived=False,
                    scorer_version__in=self._versions(),
                )
                .exists()
            )
            return replace(run, suite_has_score=has_default)
        return run

    def _version_read(self, version: ScoreDefinitionVersion) -> OfflineScorerVersionRead:
        definition = version.definition
        return OfflineScorerVersionRead(
            id=version.id,
            definition_id=definition.id,
            version=version.version,
            kind=definition.kind,
            calculation=definition.calculation,
            composition=version.composition,
            name=definition.name,
            short_name=definition.short_name,
            description=definition.description,
            archived=definition.archived,
            config=cast(dict[str, JSONValue], version.config),
        )

    def _result_read(
        self,
        result: OfflineEvaluationResult,
        *,
        content_updated_at: datetime | None,
        scorer: OfflineScorerVersionRead | None = None,
    ) -> OfflineResultRead:
        return OfflineResultRead(
            id=result.id,
            item_id=result.item_id,
            scorer=scorer if scorer is not None else self._version_read(result.scorer_version),
            status=result.status,
            input_result_ids=result.input_result_ids,
            revision=result.revision,
            score_updated_at=result.score_updated_at,
            is_stale=content_updated_at is not None and content_updated_at > result.effective_score_time,
            value=result.value,
            error_code=result.error_code,
            evaluator_trace_id=result.evaluator_trace_id,
            evaluated_at=result.evaluated_at,
            accepted_at=result.accepted_at,
            payload_state=result.payload_availability,
            payload_expires_at=result.payload_expires_at,
        )

    def _item_read(
        self,
        item: Annotated[OfflineExperimentItem, Annotations[_ItemAnnotations]],
        results: list[OfflineResultRead] | None = None,
    ) -> OfflineItemRead:
        return OfflineItemRead(
            id=item.id,
            experiment_id=item.experiment_id,
            model_version=item.resolved_model_version,
            revision=item.revision,
            content_updated_at=item.content_updated_at,
            case_key=item.case_key,
            trial=item.trial,
            dataset_item_identifier=item.dataset_item_identifier,
            dataset_item_version_identifier=item.dataset_item_version_identifier,
            dataset_item_version_id=item.dataset_item_version_id,
            application_trace_id=item.application_trace_id,
            accepted_at=item.accepted_at,
            payload_state=item.payload_availability,
            payload_expires_at=item.payload_expires_at,
            results=results or [],
        )

    def list_items(self, experiment_id: UUID, query: OfflineReadQuery) -> OfflineItemPage:
        self._require_experiment(experiment_id)
        self._validate_scorer_selection(query)
        scope = f"items:{experiment_id}"
        items = self._items().filter(experiment_id=experiment_id)
        count = items.count()
        position = self._uuid_cursor(query, scope)
        if position is not None:
            items = items.filter(id__gt=position)
        rows = list(items.order_by("id")[: query.limit + 1])
        page = cursor_page(
            rows,
            count=count,
            limit=query.limit,
            cursor_for=lambda item: self._next_cursor(query, scope, [str(item.id)]),
        )
        scorers: dict[UUID, OfflineScorerVersionRead] = {}
        if query.scorer_version_ids:
            scorers = {
                version.id: self._version_read(version)
                for version in self._versions()
                .filter(id__in=query.scorer_version_ids)
                .select_related("definition")
                .order_by("id")
            }
        cells: dict[UUID, list[OfflineResultRead]] = defaultdict(list)
        if scorers and page.results:
            item_edit_times = {item.id: item.content_updated_at for item in page.results}
            results = (
                self._results(query)
                .filter(item_id__in=item_edit_times, scorer_version_id__in=scorers)
                .order_by("scorer_version_id")
            )
            for result in results:
                cells[result.item_id].append(
                    self._result_read(
                        result,
                        content_updated_at=item_edit_times[result.item_id],
                        scorer=scorers[result.scorer_version_id],
                    )
                )
        return OfflineItemPage(
            count=page.count,
            next_cursor=page.next_cursor,
            results=[self._item_read(item, cells[item.id]) for item in page.results],
            scorer_versions=list(scorers.values()),
        )

    def get_item(self, experiment_id: UUID, item_id: UUID) -> OfflineItemRead:
        return self._item_read(self._require_item(experiment_id, item_id))

    def result_cells(self, experiment_id: UUID, query: OfflineResultCellQuery) -> OfflineResultCells:
        self._require_experiment(experiment_id)
        items = self._items().filter(experiment_id=experiment_id, id__in=query.item_ids)
        item_edit_times = dict(items.values_list("id", "content_updated_at"))
        if len(item_edit_times) != len(query.item_ids):
            raise OfflineEvaluationNotFound
        versions = list(
            self._versions().filter(id__in=query.scorer_version_ids).select_related("definition").order_by("id")
        )
        if len(versions) != len(query.scorer_version_ids):
            raise OfflineEvaluationNotFound
        scorers = {version.id: self._version_read(version) for version in versions}
        results = (
            self._results()
            .filter(item__in=items, scorer_version_id__in=scorers)
            .order_by("item_id", "scorer_version_id")
        )
        return OfflineResultCells(
            scorer_versions=list(scorers.values()),
            results=[
                self._result_read(
                    result, content_updated_at=item_edit_times[result.item_id], scorer=scorers[result.scorer_version_id]
                )
                for result in results
            ],
        )

    def list_item_results(
        self, experiment_id: UUID, item_id: UUID, query: OfflineReadQuery
    ) -> CursorPage[OfflineResultRead]:
        if not self.can_read_scores:
            raise OfflineEvaluationNotFound
        item = self._require_item(experiment_id, item_id)
        self._validate_scorer_selection(query)
        scope = f"results:{experiment_id}:{item_id}"
        results = self._results(query).filter(item_id=item_id)
        count = results.count()
        position = self._uuid_cursor(query, scope)
        if position is not None:
            results = results.filter(id__gt=position)
        rows = list(results.select_related("scorer_version__definition").order_by("id")[: query.limit + 1])
        page = cursor_page(
            rows,
            count=count,
            limit=query.limit,
            cursor_for=lambda result: self._next_cursor(query, scope, [str(result.id)]),
        )
        return CursorPage(
            count=page.count,
            next_cursor=page.next_cursor,
            results=[self._result_read(result, content_updated_at=item.content_updated_at) for result in page.results],
        )

    def get_item_payload(self, experiment_id: UUID, item_id: UUID) -> OfflinePayloadRead:
        item = self._require_item(experiment_id, item_id)
        payload_state = item.payload_availability
        payload = (
            OfflineExperimentItemPayload.objects.for_team(self.team_id).filter(item_id=item.id).first()
            if payload_state == PayloadState.AVAILABLE
            else None
        )
        return OfflinePayloadRead(
            id=item.id,
            revision=item.revision,
            deleted_at=item.payload_deleted_at,
            payload_state=payload_state,
            payload_expires_at=item.payload_expires_at,
            available=payload is not None,
            data=payload.data if payload is not None else None,
        )

    def get_result_payload(self, experiment_id: UUID, result_id: UUID) -> OfflinePayloadRead:
        result = self._results().filter(id=result_id, item__experiment_id=experiment_id).first()
        if result is None:
            raise OfflineEvaluationNotFound
        payload_state = result.payload_availability
        payload = (
            OfflineEvaluationResultPayload.objects.for_team(self.team_id).filter(result_id=result.id).first()
            if payload_state == PayloadState.AVAILABLE
            else None
        )
        return OfflinePayloadRead(
            id=result.id,
            revision=result.revision,
            deleted_at=result.payload_deleted_at,
            payload_state=payload_state,
            payload_expires_at=result.payload_expires_at,
            available=payload is not None,
            data=payload.data if payload is not None else None,
        )

    @staticmethod
    def _passing_condition(version: ScoreDefinitionVersion) -> Q | None:
        if version.definition.kind == "boolean":
            return Q(boolean_value=version.config.get("true_is_failure") is not True)
        elif version.definition.kind == "numeric":
            rule = version.config.get("passing_rule")
            if isinstance(rule, dict):
                if rule.get("operator") == "gte":
                    return Q(numeric_value__gte=rule["threshold"])
                if rule.get("operator") == "lte":
                    return Q(numeric_value__lte=rule["threshold"])
        elif version.definition.kind == "categorical":
            rule = version.config.get("passing_rule")
            if isinstance(rule, dict):
                categories = rule["categories"]
                return (
                    Q(categorical_values__contained_by=categories) & ~Q(categorical_values=[])
                    if categories
                    else Q(categorical_values=[])
                )
        return None

    @classmethod
    def _breakdown_expression(cls, breakdown: OfflineHistoryBreakdown | None, *, item_prefix: str) -> Coalesce | Value:
        if breakdown is None:
            return Value("")
        if breakdown == OfflineHistoryBreakdown.MODEL:
            return Coalesce(cls._model_expression(item_prefix=item_prefix), Value(""))
        return Coalesce(F(f"{item_prefix}experiment__{breakdown.value}"), Value(""))

    def _aggregates(
        self,
        identities: list[_SummaryIdentity],
        *,
        versions: dict[UUID, ScoreDefinitionVersion],
        breakdown: OfflineHistoryBreakdown | None = None,
        model_version: str | None = None,
    ) -> dict[_SummaryIdentity, _Aggregate]:
        selected = Q(pk__in=[])
        for identity in identities:
            selected |= Q(
                item__experiment_id=identity.experiment_id,
                scorer_version_id=identity.version_id,
                breakdown_value=identity.breakdown_value,
            )
        passing = Q(pk__in=[])
        configured_versions = set()
        for version_id, version in versions.items():
            condition = self._passing_condition(version)
            if condition is not None:
                configured_versions.add(version_id)
                passing |= Q(scorer_version_id=version_id) & condition
        results = (
            self._results(model_version=model_version)
            .annotate(breakdown_value=self._breakdown_expression(breakdown, item_prefix="item__"))
            .filter(selected)
            .order_by()
            .annotate(
                experiment_id=F("item__experiment_id"), score_passes=Case(When(passing, then=True), default=False)
            )
            .values(
                "experiment_id",
                "scorer_version_id",
                "status",
                "numeric_value",
                "boolean_value",
                "categorical_values",
                "score_passes",
                "breakdown_value",
            )
        )
        sql, params = results.query.sql_with_params()
        selected_item_groups = Q(pk__in=[])
        for experiment_id, breakdown_value in sorted(
            {(identity.experiment_id, identity.breakdown_value) for identity in identities}
        ):
            selected_item_groups |= Q(experiment_id=experiment_id, breakdown_value=breakdown_value)
        item_query = (
            self._items()
            .annotate(breakdown_value=self._breakdown_expression(breakdown, item_prefix=""))
            .filter(selected_item_groups)
            .order_by()
            .values("experiment_id", "id", "case_key", "trial", "breakdown_value")
        )
        if model_version is not None:
            item_query = item_query.filter(resolved_model_version=model_version)
        item_sql, item_params = item_query.query.sql_with_params()
        # The text conversion preserves float precision before numeric accumulation prevents overflow.
        aggregate_sql = f"""
            WITH selected AS (
                {sql}
            ), aggregates AS (
                SELECT experiment_id, scorer_version_id, breakdown_value, count(*) AS result_count,
                       count(*) FILTER (WHERE status = 'ok') AS ok_count,
                       count(*) FILTER (WHERE status = 'error') AS error_count,
                       count(*) FILTER (WHERE status = 'skipped') AS skipped_count,
                       count(*) FILTER (WHERE status = 'not_applicable') AS not_applicable_count,
                       avg(numeric_value::text::numeric) FILTER (WHERE status = 'ok') AS mean,
                       count(*) FILTER (WHERE status = 'ok' AND boolean_value IS TRUE) AS true_count,
                       count(*) FILTER (WHERE status = 'ok' AND boolean_value IS FALSE) AS false_count,
                       count(*) FILTER (WHERE status = 'ok' AND score_passes) AS pass_count
                FROM selected GROUP BY experiment_id, scorer_version_id, breakdown_value
            ), category_counts AS (
                SELECT experiment_id, scorer_version_id, breakdown_value, category, count(*) AS selected_count
                FROM selected CROSS JOIN LATERAL unnest(categorical_values) AS category
                WHERE status = 'ok'
                GROUP BY experiment_id, scorer_version_id, breakdown_value, category
            ), categories AS (
                SELECT experiment_id, scorer_version_id, breakdown_value,
                       array_agg(category ORDER BY category) AS keys,
                       array_agg(selected_count ORDER BY category) AS counts
                FROM category_counts GROUP BY experiment_id, scorer_version_id, breakdown_value
            ), coverage AS (
                SELECT experiment_id, breakdown_value, count(*) AS observed_item_count, count(DISTINCT case_key) AS distinct_case_count,
                       count(*) FILTER (WHERE case_key IS NOT NULL) AS items_with_case_key_count,
                       count(*) FILTER (WHERE case_key IS NULL) AS items_without_case_key_count,
                       count(*) FILTER (WHERE trial IS NOT NULL) AS trial_item_count,
                       count(DISTINCT (case_key, CASE WHEN case_key IS NULL THEN id END, trial))
                           FILTER (WHERE trial IS NOT NULL) AS distinct_trial_count
                FROM ({item_sql}) AS selected_items
                GROUP BY experiment_id, breakdown_value
            )
            SELECT a.experiment_id, a.scorer_version_id, a.result_count, a.ok_count, a.error_count,
                   a.skipped_count, a.not_applicable_count, a.mean, a.true_count, a.false_count,
                   c.observed_item_count, c.distinct_case_count, c.items_with_case_key_count,
                   c.items_without_case_key_count, c.trial_item_count, c.distinct_trial_count,
                   categories.keys, categories.counts, a.pass_count, a.breakdown_value
            FROM aggregates a JOIN coverage c USING (experiment_id, breakdown_value)
            LEFT JOIN categories USING (experiment_id, scorer_version_id, breakdown_value)
        """
        # One statement keeps coverage and category denominators coherent during uploads.
        with connections[results.db].cursor() as cursor:
            cursor.execute(
                aggregate_sql,
                [
                    *params,
                    *item_params,
                ],
            )
            return {
                _SummaryIdentity(experiment_id=row[0], version_id=row[1], breakdown_value=row[19]): _Aggregate(
                    count=row[2],
                    status_counts=OfflineStatusCounts(ok=row[3], error=row[4], skipped=row[5], not_applicable=row[6]),
                    # Python rounds underflow to zero; PostgreSQL's float cast rejects it.
                    mean=float(row[7]) if row[7] is not None else None,
                    true_count=row[8],
                    false_count=row[9],
                    pass_count=row[18] if row[1] in configured_versions else None,
                    coverage=_ItemCoverage(
                        observed_item_count=row[10],
                        distinct_case_count=row[11],
                        items_with_case_key_count=row[12],
                        items_without_case_key_count=row[13],
                        trial_item_count=row[14],
                        distinct_trial_count=row[15],
                    ),
                    categories=dict(zip(row[16] or [], row[17] or [])),
                )
                for row in cursor.fetchall()
            }

    def _experiment_scores(self, experiments: list[OfflineExperiment]) -> dict[UUID, ExperimentScore]:
        selected = {run.id: run.experiment_scorer_version_id for run in experiments if run.experiment_scorer_version_id}
        if not selected or not self.can_read_scores:
            return {}
        versions = {
            version.id: version
            for version in self._versions().filter(pk__in=selected.values()).select_related("definition")
        }
        anchors = {
            str(pk): definition_id
            for pk, definition_id in self._versions()
            .filter(
                id__in={spec["scorer_version_id"] for version in versions.values() for spec in version.formula_inputs}
            )
            .values_list("pk", "definition_id")
        }
        targets = {run_id: versions[version_id] for run_id, version_id in selected.items() if version_id in versions}
        complete = {
            run.id for run in experiments if run.status == OfflineExperiment.Status.COMPLETED and run.id in targets
        }
        scores = self._calculate_scores(targets, complete, anchors)
        for run in experiments:
            if run.status == OfflineExperiment.Status.FAILED and run.id in scores:
                scores[run.id] = replace(scores[run.id], status="failed")
        return scores

    def preview_experiment_score(
        self, experiment_id: UUID, *, composition: dict, kind: str, config: dict
    ) -> ExperimentScore:
        self._require_experiment(experiment_id)
        CompositeScorers.validate(
            composition=composition,
            scope="experiment",
            calculation="composite",
            kind=kind,
            config=config,
            team_id=self.team_id,
            subject=Subject(user_id=self._user_access_control.user.pk)
            if self._user_access_control is not None
            else None,
        )
        anchors = {
            str(pk): definition_id
            for pk, definition_id in self._versions()
            .filter(id__in=[spec["scorer_version_id"] for spec in composition["inputs"]])
            .values_list("pk", "definition_id")
        }
        draft = ScoreDefinitionVersion(
            definition=ScoreDefinition(
                team_id=self.team_id, name="Preview", kind=kind, scope="experiment", calculation="composite"
            ),
            version=0,
            composition=composition,
            config=config,
        )
        result = self._calculate_scores({experiment_id: draft}, {experiment_id}, anchors).get(experiment_id)
        if result is None:
            raise OfflineEvaluationNotFound
        return result

    def _calculate_scores(
        self, targets: dict[UUID, ScoreDefinitionVersion], complete: set[UUID], anchors: dict[str, UUID]
    ) -> dict[UUID, ExperimentScore]:
        targets_by_definition = {
            run_id: {anchors[spec["scorer_version_id"]] for spec in version.formula_inputs}
            for run_id, version in targets.items()
        }
        grouped: dict[tuple[UUID, UUID], list[OfflineScorerSummary]] = defaultdict(list)
        required_versions = {
            run_id: {
                (
                    anchors[spec["scorer_version_id"]],
                    UUID(spec["scorer_version_id"]) if spec.get("version_policy") == "exact" else None,
                )
                for spec in version.formula_inputs
            }
            for run_id, version in targets.items()
        }
        overlapping: dict[UUID, set[UUID]] = defaultdict(set)
        if complete:
            results = OfflineEvaluationResult.objects.for_team(self.team_id).filter(
                item__experiment_id__in=complete, scorer_definition_id__in=set(anchors.values())
            )
            observed = list(
                results.order_by()
                .values_list("item__experiment_id", "scorer_definition_id", "scorer_version_id")
                .distinct()
            )
            allowed = set(self._versions().filter(pk__in={row[2] for row in observed}).values_list("pk", flat=True))
            identities = []
            for run_id, definition_id, version_id in observed:
                if (definition_id, None) not in required_versions[run_id] and (
                    definition_id,
                    version_id,
                ) not in required_versions[run_id]:
                    continue
                if version_id not in allowed:
                    targets.pop(run_id, None)
                else:
                    identities.append(_SummaryIdentity(experiment_id=run_id, version_id=version_id))
            for identity, row in self._summaries(identities).items():
                grouped[identity.experiment_id, row.scorer.definition_id].append(row)
            combine = {
                anchors[spec["scorer_version_id"]]
                for version in targets.values()
                for spec in version.formula_inputs
                if spec.get("version_policy") == "combine"
            }
            if combine:
                duplicates = (
                    results.filter(scorer_definition_id__in=combine, status=OfflineEvaluationResult.Status.OK)
                    .order_by()
                    .values("item__experiment_id", "scorer_definition_id")
                    .annotate(results=Count("pk"), items=Count("item_id", distinct=True))
                    .filter(results__gt=F("items"))
                )
                for duplicate in duplicates:
                    overlapping[duplicate["item__experiment_id"]].add(duplicate["scorer_definition_id"])
        return {
            run_id: calculate_experiment_score(
                version,
                anchors,
                {definition_id: grouped[run_id, definition_id] for definition_id in targets_by_definition[run_id]},
                overlapping[run_id],
                complete=run_id in complete,
            )
            for run_id, version in targets.items()
        }

    def _summaries(
        self,
        identities: list[_SummaryIdentity],
        *,
        breakdown: OfflineHistoryBreakdown | None = None,
        model_version: str | None = None,
    ) -> dict[_SummaryIdentity, OfflineScorerSummary]:
        if not identities:
            return {}
        versions = {
            version.id: version
            for version in self._versions()
            .filter(id__in=[identity.version_id for identity in identities])
            .select_related("definition")
        }
        aggregates = self._aggregates(identities, versions=versions, breakdown=breakdown, model_version=model_version)
        summaries = {}
        for identity in identities:
            version = versions.get(identity.version_id)
            aggregate = aggregates.get(identity)
            if version is None or aggregate is None:
                continue
            scorer = self._version_read(version)
            counts = aggregate.coverage
            categories = []
            if scorer.kind == "categorical":
                options = scorer.config.get("options")
                for option in options if isinstance(options, list) else []:
                    if isinstance(option, dict) and isinstance(option.get("key"), str):
                        key = cast(str, option["key"])
                        count = aggregate.categories.get(key, 0)
                        categories.append(
                            OfflineCategorySummary(
                                key=key,
                                label=str(option.get("label", key)),
                                count=count,
                                rate=count / aggregate.status_counts.ok if aggregate.status_counts.ok else None,
                            )
                        )
            summaries[identity] = OfflineScorerSummary(
                scorer=scorer,
                observed_item_count=counts.observed_item_count,
                result_count=aggregate.count,
                status_counts=aggregate.status_counts,
                missing_result_count=0
                if scorer.calculation == "composite"
                else counts.observed_item_count - aggregate.count,
                not_requested_count=counts.observed_item_count - aggregate.count
                if scorer.calculation == "composite"
                else 0,
                distinct_case_count=counts.distinct_case_count,
                items_with_case_key_count=counts.items_with_case_key_count,
                items_without_case_key_count=counts.items_without_case_key_count,
                trial_item_count=counts.trial_item_count,
                distinct_trial_count=counts.distinct_trial_count,
                mean=aggregate.mean,
                true_count=aggregate.true_count if scorer.kind == "boolean" else None,
                false_count=aggregate.false_count if scorer.kind == "boolean" else None,
                true_rate=aggregate.true_count / aggregate.status_counts.ok
                if scorer.kind == "boolean" and aggregate.status_counts.ok
                else None,
                pass_count=aggregate.pass_count,
                fail_count=aggregate.status_counts.ok - aggregate.pass_count
                if aggregate.pass_count is not None
                else None,
                pass_rate=aggregate.pass_count / aggregate.status_counts.ok
                if aggregate.pass_count is not None and aggregate.status_counts.ok
                else None,
                categories=categories,
            )
        return summaries

    def list_summaries(self, experiment_id: UUID, query: OfflineReadQuery) -> CursorPage[OfflineScorerSummary]:
        if not self.can_read_scores:
            raise OfflineEvaluationNotFound
        self._require_experiment(experiment_id)
        self._validate_scorer_selection(query)
        scope = f"summaries:{experiment_id}"
        results = self._results(query).filter(item__experiment_id=experiment_id)
        groups = results.order_by("scorer_version_id").values_list("scorer_version_id", flat=True).distinct()
        count = groups.count()
        position = self._uuid_cursor(query, scope)
        if position is not None:
            groups = groups.filter(scorer_version_id__gt=position)
        rows = list(groups[: query.limit + 1])
        page = cursor_page(
            rows,
            count=count,
            limit=query.limit,
            cursor_for=lambda version_id: self._next_cursor(query, scope, [str(version_id)]),
        )
        return CursorPage(
            count=page.count,
            next_cursor=page.next_cursor,
            results=list(
                self._summaries(
                    [
                        _SummaryIdentity(experiment_id=experiment_id, version_id=version_id)
                        for version_id in page.results
                    ]
                ).values()
            ),
        )

    def scorer_history(self, definition_id: UUID, query: OfflineReadQuery) -> CursorPage[OfflineHistoryPoint]:
        query = replace(query, scorer_definition_id=definition_id)
        scorer_scope = self._validate_scorer_selection(query)
        scope = f"history:{definition_id}"
        if scorer_scope == ScoreDefinition.Scope.EXPERIMENT:
            runs = self._experiment_page(
                query, self._filter_experiments(query, history=True, experiment_scorer=True), scope
            )
            return CursorPage(
                count=runs.count,
                next_cursor=runs.next_cursor,
                results=[
                    OfflineHistoryPoint(
                        experiment=run,
                        summary=None,
                        breakdown_value=getattr(run, query.breakdown) if query.breakdown else None,
                    )
                    for run in runs.results
                ],
            )
        results = self._results(query, model_version=query.model_version).filter(
            scorer_definition_id=definition_id, item__experiment__in=self._filter_experiments(query, history=True)
        )
        results = results.annotate(breakdown_value=self._breakdown_expression(query.breakdown, item_prefix="item__"))
        groups = (
            results.order_by(
                "-item__experiment__started_at", "item__experiment_id", "scorer_version_id", "breakdown_value"
            )
            .values("item__experiment__started_at", "item__experiment_id", "scorer_version_id", "breakdown_value")
            .distinct()
        )
        count = groups.count()
        position = self._time_cursor(query, scope, history=True)
        if position is not None:
            groups = groups.filter(
                Q(item__experiment__started_at__lt=position.started_at)
                | Q(item__experiment__started_at=position.started_at, item__experiment_id__gt=position.experiment_id)
                | Q(
                    item__experiment__started_at=position.started_at,
                    item__experiment_id=position.experiment_id,
                    scorer_version_id__gt=position.version_id,
                )
                | Q(
                    item__experiment__started_at=position.started_at,
                    item__experiment_id=position.experiment_id,
                    scorer_version_id=position.version_id,
                    breakdown_value__gt=position.breakdown_value,
                )
            )
        rows = list(groups[: query.limit + 1])
        page = cursor_page(
            rows,
            count=count,
            limit=query.limit,
            cursor_for=lambda row: self._next_cursor(
                query,
                scope,
                [
                    row["item__experiment__started_at"].isoformat(),
                    str(row["item__experiment_id"]),
                    str(row["scorer_version_id"]),
                    *([row["breakdown_value"]] if query.breakdown else []),
                ],
            ),
        )
        identities = [
            _SummaryIdentity(
                experiment_id=row["item__experiment_id"],
                version_id=row["scorer_version_id"],
                breakdown_value=row["breakdown_value"],
            )
            for row in page.results
        ]
        summary_by_id = self._summaries(identities, breakdown=query.breakdown, model_version=query.model_version)
        experiments = {
            experiment.id: experiment
            for experiment in self._experiment_reads(
                list(self._experiments().filter(id__in={identity.experiment_id for identity in identities}))
            )
        }
        return CursorPage(
            count=page.count,
            next_cursor=page.next_cursor,
            results=[
                OfflineHistoryPoint(
                    experiment=experiments[identity.experiment_id],
                    summary=summary_by_id[identity],
                    breakdown_value=identity.breakdown_value or None,
                )
                for identity in identities
                if identity in summary_by_id
            ],
        )
