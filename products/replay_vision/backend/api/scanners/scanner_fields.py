"""Serializer fields for a scanner's recording filter and experiment scope, shared by the scanner and action serializers."""

from typing import Any

from django.db import models

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from posthog.models.team import Team

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade.contracts import Subject
from products.replay_vision.backend.scanner_draft.goal_matching import readable_entity_kinds
from products.replay_vision.backend.scanner_query import (
    ScannerQueryError,
    clean_scanner_query,
    query_references,
    unresolved_references,
)
from products.replay_vision.backend.scope.experiment import (
    MAX_SCOPE_VARIANTS,
    MAX_VARIANT_KEY_LENGTH,
    ExperimentScope,
    VariantsSource,
)

# A scope rides into every observation's snapshot, so a padded variant list is paid for on every
# scan. Well past any real experiment's variant count, because the flag is what limits it.


class RecordingsQueryField(serializers.JSONField):
    """A scanner's recording filter, a `RecordingsQuery`. The rules in `scanner_query` decide what a
    scanner may keep, so this only refuses a value that is not an object, before any of them reads it.

    The OpenAPI type stays open on purpose. The app types this with the query schema's own
    `RecordingsQuery`, which the generated duplicate does not accept.
    """

    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if not isinstance(value, dict):
            raise serializers.ValidationError("Recording filter must be a JSON object.")
        return value


def query_reference_error(
    query: dict[str, Any],
    *,
    team: Team,
    user_access_control: UserAccessControl,
    allowed_scopes: list[str] | None,
) -> str | None:
    """Why the actions and cohorts a recording filter names can't be used, or None when they can.

    Gated before anything resolves, so a caller without read access learns nothing about which ids
    exist. A reference the query builder cannot load would fail every estimate and every run, and
    the estimate cannot tell that apart from a timeout, so it is refused here too. Create, update,
    the estimate and the draft all run the filter, so all of them check it.
    """
    try:
        refs = query_references(query, team)
    except ScannerQueryError as error:
        return str(error)
    kinds = readable_entity_kinds(
        team_id=team.id, subject=Subject(user_id=user_access_control.user.pk), allowed_scopes=allowed_scopes
    )
    for kind, ids in (("action", refs.actions), ("cohort", refs.cohorts)):
        if ids and kind not in kinds:
            return f"This recording filter uses {kind}s, which your access doesn't cover."
    missing = unresolved_references(query, team, access_control=user_access_control)
    if missing:
        return f"This recording filter uses {', '.join(missing)}, which this project doesn't have."
    return None


def _clean_query(value: dict[str, Any]) -> dict[str, Any]:
    try:
        return clean_scanner_query(value)
    except ScannerQueryError as error:
        raise serializers.ValidationError(str(error))


class ScannerExperimentTargetingSerializer(serializers.Serializer):
    """The experiment a scanner watches. Scans derive their person-scoped exposure filter from
    this blob at query time, so it is the only place an experiment can enter a scanner's
    targeting — which is what lets the write-side access check and read-side redaction cover it."""

    experiment_id = serializers.IntegerField(
        min_value=1,
        help_text="The experiment the scanner watches.",
    )
    variant = serializers.CharField(
        max_length=400,
        allow_blank=False,
        allow_null=True,
        required=False,
        default=None,
        help_text="Narrow to sessions of people exposed to this variant. Null means every variant.",
    )


class ScannerScopeKind(models.TextChoices):
    EXPERIMENT = ExperimentScope.kind, "Experiment"


class ScannerExperimentScopeSerializer(serializers.Serializer):
    """An experiment scope: the sessions of people exposed to an experiment, labeled by variant."""

    kind = serializers.ChoiceField(
        choices=ScannerScopeKind.choices,
        help_text="The kind of scope. Only `experiment` exists today.",
    )
    experiment_id = serializers.IntegerField(
        min_value=1,
        help_text="The experiment whose exposed sessions the scanner watches.",
    )
    variants = serializers.ListField(
        child=serializers.CharField(max_length=MAX_VARIANT_KEY_LENGTH, allow_blank=False),
        allow_empty=False,
        max_length=MAX_SCOPE_VARIANTS,
        # Not required only while rows exist whose scope the mirror derived from a legacy store
        # that named no variant. The backfill gives every row an explicit list and makes it
        # required again.
        required=False,
        help_text=(
            "Every variant the scanner watches, named explicitly, with no repeats. Read them from "
            "the experiment first, because a variant added to the experiment later is not watched "
            "until it is added here. Absent only on a scope carried over from the older targeting "
            "shapes, which watches every variant."
        ),
    )
    variants_source = serializers.ChoiceField(
        choices=VariantsSource.choices,
        required=False,
        help_text=(
            "Whether `variants` was the experiment's full variant set when the scanner was made, "
            "or a subset someone picked. The launch receiver adds new variants only to the first."
        ),
    )
    # Declared so a caller that sends back the scope it read keeps them. `to_internal_value` returns
    # only the declared fields, so an undeclared setting is dropped from the resend, and every
    # changed-scope guard compares that stripped dict against the full stored blob: an unchanged
    # resend reads as a new scope write, which overwrites the setting with its default. A scanner
    # sampling proportionally would start sampling evenly on its next sweep, and one waiting for a
    # launch would stop waiting. `required=False` and the stored blob's `exclude_defaults` keep a
    # defaulted value out of what is persisted, so the shape the mirror compares against is unchanged.
    balance = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether the budget is spent about evenly across the watched variants. False samples "
            "them proportionally to the experiment's rollout. Defaults to true."
        ),
    )
    start_on_launch = serializers.BooleanField(
        required=False,
        help_text=(
            "Whether a scanner saved off against a draft experiment turns itself on when that "
            "experiment launches. Cleared once it starts. Defaults to false."
        ),
    )

    def validate_variants(self, value: list[str]) -> list[str]:
        """Refuse repeats rather than dropping them, because a caller that sent the same variant
        twice means something different from the deduplicated list it would otherwise store."""
        if len(set(value)) != len(value):
            raise serializers.ValidationError("Name each variant once.")
        return value


SCOPE_SERIALIZERS: dict[str, type[serializers.Serializer]] = {
    ExperimentScope.kind: ScannerExperimentScopeSerializer,
}


@extend_schema_field(ScannerExperimentScopeSerializer(allow_null=True))
class ScannerScopeField(serializers.JSONField):
    """The scope blob, validated whole against the serializer its `kind` names.

    A JSONField subclass for the same reason as `ScannerExperimentTargetingField`: a partial PATCH
    must not save a half-filled scope, and DRF propagates the parent's `partial` into a nested
    serializer. Each write goes through a fresh non-partial serializer instead.
    """

    def to_internal_value(self, data: Any) -> Any:
        data = super().to_internal_value(data)
        if data is None:
            return None
        if not isinstance(data, dict):
            raise serializers.ValidationError("Scope must be an object.")
        kind = data.get("kind")
        nested_cls = SCOPE_SERIALIZERS.get(kind) if isinstance(kind, str) else None
        if nested_cls is None:
            known = ", ".join(sorted(SCOPE_SERIALIZERS))
            raise serializers.ValidationError({"kind": f"Unknown scope kind. Known kinds: {known}."})
        nested = nested_cls(data=data)
        nested.is_valid(raise_exception=True)
        return dict(nested.validated_data)


@extend_schema_field(ScannerExperimentTargetingSerializer(allow_null=True))
class ScannerExperimentTargetingField(serializers.JSONField):
    """The experiment-targeting blob, always validated whole.

    A JSONField subclass rather than a nested serializer field so a partial PATCH can't save a
    half-filled object: DRF propagates the parent's `partial` into nested serializers, but this
    validates every write through a fresh non-partial serializer. Decorating the class (not an
    instance) is what makes `extend_schema_field` land, so the generated types get the real shape.
    """

    def to_internal_value(self, data: Any) -> Any:
        data = super().to_internal_value(data)
        if data is None:
            return None
        nested = ScannerExperimentTargetingSerializer(data=data)
        nested.is_valid(raise_exception=True)
        return dict(nested.validated_data)
