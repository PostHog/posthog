"""Experiment saved metric service — single source of truth for saved metric business logic."""

from typing import Any
from uuid import uuid4

from django.db import transaction

from rest_framework.exceptions import PermissionDenied, ValidationError

from posthog.models.team.team import Team

from products.experiments.backend.health.metric_compiles import MetricCompiler
from products.experiments.backend.metric_resolution import apply_saved_metric_overrides
from products.experiments.backend.metric_utils import without_action_names
from products.experiments.backend.metric_validation import (
    extract_entity_nodes,
    parse_and_validate_metric,
    validate_metric_action_ids,
)
from products.experiments.backend.models.experiment import (
    ExperimentSavedMetric,
    ExperimentToSavedMetric,
    saved_metric_has_legacy_query,
)
from products.experiments.backend.warehouse_access_control import (
    changed_metric_definitions,
    enforce_metrics_compile,
    metric_compiler_for,
    validate_warehouse_metrics,
)
from products.experiments.backend.warehouse_native_sources import (
    validate_metric_warehouse_native_sources,
    validate_saved_metric_query_against_linked_experiments,
)


class ExperimentSavedMetricService:
    """Single source of truth for experiment saved metric business logic."""

    def __init__(self, team: Team, user: Any):
        self.team = team
        self.user = user

    @classmethod
    def validate_query(cls, query: dict | None) -> None:
        """Validate saved metric queries accepted by the API layer."""
        if not query:
            raise ValidationError("Query is required to create a saved metric")
        parse_and_validate_metric(query, error_prefix="Invalid metric: ")

    @transaction.atomic
    def create_saved_metric(
        self,
        *,
        name: str,
        query: dict,
        description: str | None = None,
    ) -> ExperimentSavedMetric:
        """Create a saved metric with full business-logic validation."""
        normalized_query = self.normalize_query_for_write(query)
        validate_metric_action_ids([normalized_query], self.team, user=self.user)
        validate_warehouse_metrics([normalized_query], team=self.team, user=self.user)
        validate_metric_warehouse_native_sources([normalized_query], team=self.team, user=self.user)

        return ExperimentSavedMetric.objects.create(
            team=self.team,
            created_by=self.user,
            name=name,
            description=description,
            query=normalized_query,
        )

    @transaction.atomic
    def update_saved_metric(self, saved_metric: ExperimentSavedMetric, update_data: dict) -> ExperimentSavedMetric:
        """Update a saved metric with full business-logic validation."""
        self._assert_team_ownership(saved_metric)
        self._validate_update_payload(update_data, saved_metric)

        if "query" in update_data:
            update_data["query"] = self.normalize_query_for_write(
                update_data["query"], existing_query=saved_metric.query
            )
            _, stored_action_ids = extract_entity_nodes([saved_metric.query] if saved_metric.query else [])
            validate_metric_action_ids(
                [update_data["query"]], self.team, user=self.user, known_action_ids=stored_action_ids
            )
            validate_warehouse_metrics([update_data["query"]], team=self.team, user=self.user)
            validate_saved_metric_query_against_linked_experiments(
                saved_metric, update_data["query"], team=self.team, user=self.user
            )
            validate_metric_warehouse_native_sources([update_data["query"]], team=self.team, user=self.user)

        if "query" in update_data:
            self._enforce_linked_experiments_compile(saved_metric, update_data["query"])

        for attr, value in update_data.items():
            setattr(saved_metric, attr, value)

        if update_data:
            saved_metric.save()

        return saved_metric

    def _enforce_linked_experiments_compile(self, saved_metric: ExperimentSavedMetric, query: dict) -> None:
        # The lock serializes this edit with an experiment save that links the metric, so the links read below
        # include every committed link.
        stored_query = ExperimentSavedMetric.objects.select_for_update().only("query").get(pk=saved_metric.pk).query
        # A deleted experiment keeps its links, and a restore doesn't compile them, so it is compiled too.
        links = ExperimentToSavedMetric.objects.filter(
            saved_metric=saved_metric, experiment__team_id=self.team.id
        ).select_related("experiment__team", "experiment__feature_flag")
        compiler: MetricCompiler | None = None
        for link in links:
            previous = [apply_saved_metric_overrides(stored_query, link.metadata)] if stored_query else []
            current = [apply_saved_metric_overrides(query, link.metadata)]
            changed = changed_metric_definitions(previous, current, exposure_changed=False)
            if not changed:
                continue
            compiler = (
                metric_compiler_for(link.experiment, user=self.user)
                if compiler is None
                else compiler.for_experiment(link.experiment)
            )
            try:
                enforce_metrics_compile(compiler, changed)
            except (PermissionDenied, ValidationError) as error:
                # The editor may not be allowed to see the linked experiment, so the message doesn't name it.
                detail = error.detail[0] if isinstance(error.detail, list) else error.detail
                raise type(error)(f"An experiment that uses this metric can't calculate it. {detail}")

    @transaction.atomic
    def delete_saved_metric(self, saved_metric: ExperimentSavedMetric) -> None:
        """Delete a saved metric."""
        self._assert_team_ownership(saved_metric)
        saved_metric.delete()

    def _assert_team_ownership(self, saved_metric: ExperimentSavedMetric) -> None:
        if saved_metric.team_id != self.team.id:
            raise ValidationError("Saved metric does not exist or does not belong to this project")

    @classmethod
    def normalize_query_for_write(cls, query: dict, *, existing_query: dict | None = None) -> dict:
        existing_uuid = existing_query.get("uuid") if existing_query else None
        # Clients resend the whole query on any edit, including a rename or a tag change. A stored
        # query that comes back unchanged is not validated again, so a rule added after it was saved
        # does not block those edits.
        is_unchanged = (
            bool(query)
            and existing_query is not None
            and without_action_names(query) == without_action_names(existing_query)
        )
        if not is_unchanged:
            cls.validate_query(query)

        normalized_query = dict(query)
        incoming_uuid = normalized_query.get("uuid")

        if existing_uuid and incoming_uuid and incoming_uuid != existing_uuid:
            raise ValidationError("Saved metric UUID cannot be changed")

        if existing_uuid:
            normalized_query["uuid"] = existing_uuid
        else:
            # A caller promoting an inline metric sends its uuid; keeping it would make the
            # shared metric and the inline one read each other's results.
            normalized_query["uuid"] = str(uuid4())

        return normalized_query

    @staticmethod
    def _validate_update_payload(update_data: dict, saved_metric: ExperimentSavedMetric) -> None:
        # Block all updates to legacy saved metrics
        if saved_metric_has_legacy_query(saved_metric):
            raise ValidationError(
                "This saved metric uses a legacy query format and cannot be updated. "
                "Please create a new saved metric with the ExperimentMetric format instead."
            )

        expected_keys = {
            "name",
            "description",
            "query",
        }
        extra_keys = set(update_data.keys()) - expected_keys

        if extra_keys:
            raise ValidationError(f"Can't update keys: {', '.join(sorted(extra_keys))} on ExperimentSavedMetric")
