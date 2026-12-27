from collections.abc import Collection
from typing import TYPE_CHECKING, Final, Optional, cast

from django.db.models import Case, CharField, Count, Exists, Model, OuterRef, QuerySet, Value, When
from django.db.models.fields.reverse_related import ForeignObjectRel

from rest_framework import serializers

from products.approvals.backend.coverage import (
    adoption_drops_approval_cover,
    adoption_skips_enable_review,
    release_drops_approval_cover,
)
from products.feature_flags.backend.facade.config import detect_config_format

if TYPE_CHECKING:
    from products.feature_flags.backend.models.feature_flag import FeatureFlag

FLAG_OWNER_EXPERIMENT: Final = "experiment"
FLAG_OWNER_SURVEY: Final = "survey"
FLAG_OWNER_PRODUCT_TOUR: Final = "product_tour"
FLAG_OWNER_EARLY_ACCESS: Final = "early_access_feature"

# Serializer context key that names the product a create mints its flag for. Only the flag facade
# sets it, from `create_flag(owner=...)`. Request data never reaches serializer context, so a caller
# of the public flag API cannot claim an owner to move a flag out of the `feature_flag.*` policies.
MINTED_OWNER_CONTEXT_KEY = "approval_minted_owner_kind"

_OWNER_LABELS = {
    FLAG_OWNER_EXPERIMENT: "an experiment",
    FLAG_OWNER_SURVEY: "a survey",
    FLAG_OWNER_PRODUCT_TOUR: "a product tour",
    FLAG_OWNER_EARLY_ACCESS: "an early access feature",
}

# `linked_flag` is absent on purpose: a survey or product tour may point at another product's flag
# to target its audience, which references the flag without owning it.
#
# The third element names the manager to read the relation through, or None for the default one.
# Django builds a reverse accessor from the related model's default manager, and
# `ProductTour.objects` hides archived tours. An archived tour keeps its `internal_targeting_flag`,
# so the default manager would report that flag as free while a tour still holds it, and
# unarchiving the tour would then produce the second owner this module exists to prevent.
#
# Experiments need the opposite correction, because `Experiment.objects` keeps soft-deleted rows
# and a deleted experiment leaves no page where a user could unlink its flag.
_OWNING_ACCESSORS: tuple[tuple[str, str, str | None], ...] = (
    ("experiment_set", FLAG_OWNER_EXPERIMENT, "live_objects"),
    ("surveys_targeting_flag", FLAG_OWNER_SURVEY, None),
    ("surveys_internal_targeting_flag", FLAG_OWNER_SURVEY, None),
    ("surveys_internal_response_sampling_flag", FLAG_OWNER_SURVEY, None),
    ("product_tours_internal_targeting_flag", FLAG_OWNER_PRODUCT_TOUR, "all_objects"),
    ("features", FLAG_OWNER_EARLY_ACCESS, None),
)


# Relations onto FeatureFlag that deliberately do not confer ownership. Listed rather than
# inferred, so "standalone" is a classification somebody made instead of whatever was left over.
# `test_flag_ownership_relations_are_classified` fails when a relation appears in neither list,
# which is what stops a new owning product being read as standalone because nobody registered it.
_REFERENCE_ACCESSORS: frozenset[str] = frozenset(
    {
        # A survey or tour may point at another product's flag to target its audience.
        "surveys_linked_flag",
        "product_tours_linked_flag",
        # Evaluation and override bookkeeping, not a product that owns the flag.
        "flag_evaluation_contexts",
        "featureflagoverride_set",
        "featureflagdashboards_set",
        # A code analysis reads where the repository checks the flag. It doesn't own the flag.
        "code_analyses",
        # Replication links a flag to its copies in other projects. The flag product owns both sides.
        "replicas",
        "replica_state",
        # An observation window watches an edit of the flag for rollback suggestions. It doesn't own the flag.
        "observation_windows",
    }
)


def flag_owner_label(kind: str) -> str:
    """The owning product as it is named to a user, such as "an experiment"."""
    return _OWNER_LABELS[kind]


def flag_owner_kind(flag: "FeatureFlag") -> str | None:
    """Return the product that owns this flag, or None when nothing owns it.

    `assert_flag_available_for` keeps a flag to one owning product. A flag adopted in a race, or
    before that check existed, can have two, and this returns only the first in `_OWNING_ACCESSORS`
    order.
    """
    for accessor, kind, manager in _OWNING_ACCESSORS:
        related = getattr(flag, accessor)
        if manager is not None:
            related = related(manager=manager)
        if related.exists():
            return kind
    return None


def assert_flag_available_for(flag: "FeatureFlag", *, product: str, links_a_rule: bool = False) -> None:
    """Reject adopting a flag that a different product already owns.

    What must stay unambiguous is the owning *product*, not the owning object. Two experiments
    sharing one flag leave one owner, so this permits it; a product that wants one object per flag
    enforces that itself, as early access features do.

    Call this only when a write points a product at a flag it did not point at before. Re-saving a
    parent that already owns the flag must not raise, so the caller compares the incoming id
    against the stored one first.

    Reject it too when the adoption would leave the flag less governed by approval policies, or
    would skip the review the product gives to turning a flag on. Which policies cover a flag
    follows its owner, so either is a way around a policy rather than a routine edit. See
    approvals' `coverage` module for when this applies.

    This reads before the caller writes, so two products adopting the same free flag at the same
    moment can both pass. No database constraint can span the four owning tables, so the remaining
    window is accepted rather than locked.

    A flag stored in another config format is not available either: every adopting product reads
    and writes its document as config version 1. The exception is a caller that links one rule of a
    config version 2 flag and writes nothing to the flag, which says so with `links_a_rule`.
    """
    config_format = detect_config_format(flag.filters).kind
    if config_format != "v1" and not (links_a_rule and config_format == "v2"):
        raise serializers.ValidationError(
            f"The feature flag {flag.key} uses a configuration format that {_OWNER_LABELS[product]} "
            "cannot use yet. Pick a different flag."
        )
    owner = flag_owner_kind(flag)
    if owner is not None and owner != product:
        raise serializers.ValidationError(
            f"The feature flag {flag.key} already belongs to {_OWNER_LABELS[owner]}. "
            f"Pick a different flag, or edit this one where it is already used."
        )
    if adoption_drops_approval_cover(owner, product, flag.team, flag.team.organization):
        raise serializers.ValidationError(
            f"Changes to the feature flag {flag.key} need approval, and {_OWNER_LABELS[product]} "
            f"cannot keep that. Pick a different flag, or make a new one."
        )
    if adoption_skips_enable_review(flag.active, owner, product, flag.team, flag.team.organization):
        raise serializers.ValidationError(
            f"The feature flag {flag.key} is already on, and turning it on for {_OWNER_LABELS[product]} "
            f"needs approval. Turn the flag off first, or make a new one."
        )


def assert_flag_releasable_by(flag: "FeatureFlag", *, product: str) -> None:
    """Reject letting go of a flag when that would leave it less governed by approval policies.

    The mirror of the cover check in `assert_flag_available_for`. Which policies cover a flag
    follows its owner, so the release of a flag changes that cover just as an adoption does, and
    a release needs no second product to take the flag on.

    Call this where a product stops owning a flag, which is where its last owning row goes away.
    """
    if release_drops_approval_cover(product, flag.team, flag.team.organization):
        raise serializers.ValidationError(
            f"Changes to the feature flag {flag.key} need approval, and a flag that no product owns "
            f"cannot keep that. Ask an organization admin to add an approval policy for feature flags, "
            f"or point another product at this flag first."
        )


def _owning_conditions(model: type[Model]) -> list[tuple[str, Exists]]:
    """One EXISTS per owning relation, in the order `flag_owner_kind` checks them.

    Built from `_OWNING_ACCESSORS` rather than written out, so a relation cannot be classified in
    one place and missed in the other. The manager matters for the same reason it does there: an
    archived product tour still holds its flag.
    """
    relations = {
        relation.get_accessor_name(): relation
        for relation in model._meta.get_fields()
        if isinstance(relation, ForeignObjectRel)
    }
    conditions = []
    for accessor, kind, manager in _OWNING_ACCESSORS:
        relation = relations[accessor]
        # Every accessor in `_OWNING_ACCESSORS` names a concrete reverse relation, so the related
        # model is a model class rather than the "self" sentinel the field type allows.
        related_model = cast(type[Model], relation.related_model)
        objects = getattr(related_model, manager) if manager else related_model._default_manager
        conditions.append((kind, Exists(objects.filter(**{relation.field.name: OuterRef("pk")}))))
    return conditions


def flag_owner_kind_among(flag: "FeatureFlag", kinds: Collection[str]) -> str | None:
    """Return the first of `kinds` that owns this flag, in `_OWNING_ACCESSORS` order, or None.

    Use this when one of `kinds` matters even if another product owns the flag too, which
    `flag_owner_kind` can hide. It checks only the relations of `kinds`, in one query.
    """
    whens = [When(condition, then=Value(kind)) for kind, condition in _owning_conditions(type(flag)) if kind in kinds]
    return (
        type(flag)
        .objects_including_soft_deleted.filter(pk=flag.pk, team_id=flag.team_id)
        .annotate(owner_kind=Case(*whens, default=Value(None, output_field=CharField())))
        .values_list("owner_kind", flat=True)
        .first()
    )


def owner_kind_counts(flags: "QuerySet[FeatureFlag]") -> dict[Optional[str], int]:
    """Count the flags in a queryset by the product that owns each one.

    The same classification and the same precedence as `flag_owner_kind`, as one query, because
    the populations worth counting are too large to classify row by row. A flag no product owns
    counts under None, exactly as that function reports it.
    """
    rows = flags.annotate(owner_kind=_owner_kind(flags.model)).values("owner_kind").annotate(total=Count("id"))
    return {row["owner_kind"]: row["total"] for row in rows}


def owned_flag_ids(flags: "QuerySet[FeatureFlag]") -> frozenset[int]:
    """The ids of the flags in a queryset that a product owns, with the classification of `flag_owner_kind`, as one
    query."""
    owned = flags.annotate(owner_kind=_owner_kind(flags.model)).filter(owner_kind__isnull=False)
    return frozenset(owned.values_list("id", flat=True))


def _owner_kind(model: type[Model]) -> Case:
    whens = [When(condition, then=Value(kind)) for kind, condition in _owning_conditions(model)]
    return Case(*whens, default=Value(None, output_field=CharField()))
