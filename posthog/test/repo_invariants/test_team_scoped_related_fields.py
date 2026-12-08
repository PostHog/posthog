from collections.abc import Iterator

from django.urls import get_resolver

from rest_framework import serializers

from posthog.api.scoped_related_fields import is_team_owned

# Each of these checks the team of the object by hand. Scope the field instead, then take its line out.
UNSCOPED_FIELDS_BASELINE = {
    "posthog.api.comments.CommentSerializer.source_comment",
    "posthog.api.materialized_column_slot.MaterializedColumnSlotSerializer.property_definition",
    "posthog.api.user.ScenePersonalisationBasicSerializer.dashboard",
    "products.ai_observability.backend.api.evaluation_reports.EvaluationReportListSerializer.evaluation",
    "products.ai_observability.backend.api.evaluation_reports.EvaluationReportSerializer.evaluation",
    "products.experiments.backend.experiment_service._SavedMetricLinkWriteSerializer.experiment",
    "products.experiments.backend.experiment_service._SavedMetricLinkWriteSerializer.saved_metric",
    "products.groups.backend.presentation.views.GroupTypeSerializer.detail_dashboard",
}


def _subclasses(cls: type[serializers.ModelSerializer]) -> Iterator[type[serializers.ModelSerializer]]:
    for subclass in cls.__subclasses__():
        yield subclass
        yield from _subclasses(subclass)


def _model_serializers() -> Iterator[type[serializers.ModelSerializer]]:
    # Loading the URL patterns imports every API module, so every serializer class exists.
    _ = get_resolver().url_patterns
    for serializer_class in set(_subclasses(serializers.ModelSerializer)):
        module = serializer_class.__module__
        if not module.startswith(("posthog.", "ee.", "products.")) or ".test" in module:
            continue
        if getattr(getattr(serializer_class, "Meta", None), "model", None) is not None:
            yield serializer_class


def _unscoped_team_owned_fields() -> set[str]:
    unscoped: set[str] = set()
    for serializer_class in _model_serializers():
        for name, field in serializer_class(context={}).fields.items():
            if field.read_only:
                continue
            relation = field.child_relation if isinstance(field, serializers.ManyRelatedField) else field
            if type(relation) is not serializers.PrimaryKeyRelatedField:
                continue
            model = getattr(getattr(relation, "queryset", None), "model", None)
            if model is not None and is_team_owned(model):
                unscoped.add(f"{serializer_class.__module__}.{serializer_class.__qualname__}.{name}")
    return unscoped


def test_writable_relations_to_team_owned_models_are_team_scoped() -> None:
    unscoped = _unscoped_team_owned_fields()

    added = sorted(unscoped - UNSCOPED_FIELDS_BASELINE)
    assert not added, (
        "These fields take the id of a team-owned object without a team scope, so an id of another team\n"
        "gets a different error than an id that does not exist. Add `TeamScopedRelationsMixin` to the\n"
        "serializer, or declare the field with a scoped field from posthog/api/scoped_related_fields.py:\n  "
        + "\n  ".join(added)
    )

    removed = sorted(UNSCOPED_FIELDS_BASELINE - unscoped)
    assert not removed, "Remove these fields from UNSCOPED_FIELDS_BASELINE, they are scoped now:\n  " + "\n  ".join(
        removed
    )
