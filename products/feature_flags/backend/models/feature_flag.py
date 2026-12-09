import copy
from typing import TYPE_CHECKING, Any, Optional

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import DatabaseError, models, router
from django.db.models import BooleanField, F, Func, IntegerField, Q, QuerySet, Value
from django.db.models.fields.json import KeyTransform
from django.http import HttpRequest
from django.utils import timezone

from posthog.constants import ENRICHED_DASHBOARD_INSIGHT_IDENTIFIER
from posthog.exceptions import InvalidScheduledChange
from posthog.migration_helpers import deprecate_field
from posthog.models.activity_logging.model_activity import ModelActivityMixin
from posthog.models.file_system.constants import DEFAULT_SURFACE
from posthog.models.file_system.file_system_mixin import FileSystemSyncMixin
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.property import GroupTypeIndex
from posthog.models.tagged_items_relation import Taggable
from posthog.models.utils import RootTeamManager, RootTeamMixin, RootTeamQuerySet

from products.cohorts.backend.models.cohort import Cohort, CohortOrEmpty
from products.experiments.backend.facade.feature_flags import flag_ids_with_live_experiment
from products.feature_flags.backend.facade.config import (
    ConfigFormatError,
    ConfigV1,
    decode_config,
    require_v1_config,
    v2_config_lookup,
)
from products.feature_flags.backend.facade.references import InvalidIds, references
from products.feature_flags.backend.facade.rules import (
    ExperimentRuleError,
    experiment_rule_variant_count_jsonpath,
    experiment_rule_variant_counts,
)
from products.feature_flags.backend.reserved_variant_keys import (
    is_reserved_variant_key,
    non_string_variants,
    reserved_variant_key_message,
    unheld_non_string_variant,
    variant_keys,
)
from products.feature_flags.backend.variant_rollout import format_variant_rollout_sum, variant_rollout_sum_is_100

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import RelatedManager

    from posthog.models.activity_logging.activity_log import ActivityContextBase, Trigger
    from posthog.models.team import Team

    from products.experiments.backend.facade.contracts import LinkedExperiment
    from products.feature_flags.backend.models.evaluation_context import FeatureFlagEvaluationContext


def default_filters() -> dict:
    return {"groups": []}


def build_scheduled_change_serializer_data(flag: "FeatureFlag", payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Shape a scheduled-change payload into the serializer data applying it would produce.

    Single source of truth for both the creation-time approval gate
    (``products.approvals.backend.scheduled_changes.scheduled_change_serializer_data``) and the
    apply-time dispatcher (``FeatureFlag.scheduled_changes_dispatcher``), so the change the gate
    evaluates is exactly the change the applier makes — previously two hand-kept-in-sync copies,
    and the deep-copy-before-mutating fix had to be patched into both separately.

    Returns ``{"active": ...}`` / ``{"filters": ...}`` for a recognized payload, or ``None`` when
    the payload is malformed (missing ``operation``/``value``) or its operation is unrecognized.
    Callers decide what ``None`` means: the gate declines to gate an uninterpretable change; the
    dispatcher raises. Apply-time-only validation (variant rollout sums, payload-key matching)
    stays in the dispatcher.

    Raises ``ConfigFormatError`` when any operation other than ``update_status`` targets a flag
    whose ``filters`` is not config version 1. ``update_status`` never reads ``filters``, so it
    never raises.
    """
    operation = payload.get("operation")
    if operation is None or "value" not in payload:
        return None
    value = payload["value"]

    if operation == "update_status":
        return {"active": value}

    current_filters = flag.get_filters()
    # The merges below are v1 merges; a target in another format fails closed here.
    require_v1_config(current_filters)

    if operation == "add_release_condition":
        new_groups = value.get("groups", []) if isinstance(value, dict) else []
        return {
            "filters": {
                **current_filters,
                "groups": current_filters.get("groups", []) + new_groups,
            }
        }

    if operation == "update_variants":
        if not isinstance(value, dict):
            return None
        new_variants = value.get("variants", [])
        new_payloads = value.get("payloads", {})
        if not new_variants:
            # Clearing variants makes the flag boolean; the canonical stored shape for that is
            # multivariate: null. {"variants": []} is an invalid shape (#50084) that migration
            # 0007 cleaned and the filters serializer rejects.
            updated_multivariate = None
        else:
            # Deep-copy before mutating: current_filters is flag.filters (a live reference), so
            # assigning into its nested multivariate dict would mutate the flag's pre-change state
            # in place and defeat the approval gate's old-vs-new comparison.
            updated_multivariate = copy.deepcopy(current_filters.get("multivariate") or {})
            updated_multivariate["variants"] = new_variants
        return {
            "filters": {
                **current_filters,
                "multivariate": updated_multivariate,
                "payloads": new_payloads,
            }
        }

    return None


# The single flag-side rule for "this flag can back an experiment": multivariate with
# 2-20 variants, or for a flag with rules (config version 2) an experiment rule with
# 2-20 variants. No variant key is required — the baseline defaults to 'control' when
# present, else the first variant (see get_baseline_variant_key). Enforced in three
# matching shapes — experiment_eligibility_error (in-memory), FeatureFlagQuerySet.
# eligible_for_experiment (JSONB filter), and FeatureFlagSerializer.is_eligible_for_experiment
# (API field).
EXPERIMENT_MIN_VARIANTS = 2
EXPERIMENT_MAX_VARIANTS = 20


def experiment_eligibility_error(variants: list[dict[str, Any]] | None) -> str | None:
    """Why these flag variants can't back an experiment, or None when they can."""
    return experiment_variant_count_error(len(variants or []))


def experiment_variant_count_error(variant_count: int) -> str | None:
    """Why a flag or an experiment rule with this many variants can't back an experiment, or None when it can."""
    if variant_count < EXPERIMENT_MIN_VARIANTS:
        return "Feature flag must have at least 2 variants (a baseline and at least one test variant)"
    if variant_count > EXPERIMENT_MAX_VARIANTS:
        return f"Feature flag must have at most {EXPERIMENT_MAX_VARIANTS} variants"
    return None


class FeatureFlagQuerySet(RootTeamQuerySet):
    def eligible_for_experiment(self) -> "FeatureFlagQuerySet":
        """JSONB twin of FeatureFlag.is_eligible_for_experiment."""
        return self.annotate(
            _experiment_variant_count=Func(
                KeyTransform("variants", KeyTransform("multivariate", "filters")),
                function="jsonb_array_length",
                output_field=IntegerField(),
            ),
            _has_eligible_experiment_rule=Func(
                F("filters"),
                Value(experiment_rule_variant_count_jsonpath(EXPERIMENT_MIN_VARIANTS, EXPERIMENT_MAX_VARIANTS)),
                function="jsonb_path_exists",
                output_field=BooleanField(),
            ),
        ).filter(
            Q(
                _experiment_variant_count__gte=EXPERIMENT_MIN_VARIANTS,
                _experiment_variant_count__lte=EXPERIMENT_MAX_VARIANTS,
            )
            | Q(_has_eligible_experiment_rule=True, **v2_config_lookup())
        )


class FeatureFlagManager(RootTeamManager):
    def get_queryset(self) -> FeatureFlagQuerySet:
        return FeatureFlagQuerySet(self.model, using=self._db).exclude(deleted=True)


class FeatureFlag(Taggable, FileSystemSyncMixin, ModelActivityMixin, RootTeamMixin, models.Model):
    # Reverse relation from FeatureFlagEvaluationContext.feature_flag (related_name="flag_evaluation_contexts").
    if TYPE_CHECKING:
        flag_evaluation_contexts: RelatedManager[FeatureFlagEvaluationContext]

    # Never persisted. A caller that rewrites the flag as a side effect of another action
    # (for example the experiment exposure freeze) sets this before the gated write; the
    # activity-log receiver reads it so the entry does not render as a manual edit.
    _activity_trigger: "Trigger | None" = None
    # Never persisted. The update serializer sets this before the write when the request carries a rollback reason,
    # so the reason lands on the activity log entry of the same edit.
    _activity_context: "ActivityContextBase | None" = None

    # When adding new fields, make sure to update organization_feature_flags.py::copy_flags
    key = models.CharField(max_length=400)
    name = models.TextField(
        blank=True
    )  # contains description for the FF (field name `name` is kept for backwards-compatibility)

    filters = models.JSONField(default=default_filters)
    # DEPRECATED: rollout percentage now lives in filters["groups"][N]["rollout_percentage"]
    rollout_percentage = deprecate_field(models.IntegerField(null=True, blank=True))

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")
    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(null=True, auto_now=True)
    deleted = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    # Archived flags are "done for good" (e.g. a finished experiment's flag): hidden from
    # the flag list by default but kept so linked experiments/surveys retain their data.
    # An archived flag must be disabled — enforced at the DB level by the
    # `archived_flag_must_be_disabled` check constraint below, so writers that bypass the
    # serializer (e.g. the experiment service) can't persist an archived-but-still-serving flag.
    archived = models.BooleanField(default=False, db_default=False)
    rollback_suggestions_disabled = models.BooleanField(default=False, db_default=False)

    version = models.IntegerField(default=1, null=True)
    last_modified_by = models.ForeignKey(
        "posthog.User",
        on_delete=models.SET_NULL,
        null=True,
        related_name="updated_feature_flags",
        db_index=False,
    )

    ensure_experience_continuity = models.BooleanField(default=False, null=True, blank=True)
    usage_dashboard = models.ForeignKey(
        "dashboards.Dashboard", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    analytics_dashboards: models.ManyToManyField = models.ManyToManyField(
        "dashboards.Dashboard",
        through="FeatureFlagDashboards",
        related_name="+",
    )
    # whether a feature is sending us rich analytics, like views & interactions.
    has_enriched_analytics = models.BooleanField(default=False, null=True, blank=True)

    is_remote_configuration = models.BooleanField(default=False, null=True, blank=True)
    has_encrypted_payloads = models.BooleanField(default=False, null=True, blank=True)

    EVALUATION_RUNTIME_CHOICES = [
        ("server", "Server"),
        ("client", "Client"),
        ("all", "All"),
    ]
    evaluation_runtime = models.CharField(
        max_length=10,
        choices=EVALUATION_RUNTIME_CHOICES,
        default="all",
        null=True,
        blank=True,
        help_text="Specifies where this feature flag should be evaluated",
    )

    BUCKETING_IDENTIFIER_CHOICES = [
        ("distinct_id", "User ID (default)"),
        ("device_id", "Device ID"),
    ]
    bucketing_identifier = models.CharField(
        max_length=50,
        choices=BUCKETING_IDENTIFIER_CHOICES,
        default="distinct_id",
        null=True,
        blank=True,
        help_text="Identifier used for bucketing users into rollout and variants",
    )

    # Cache projection: stored in Redis but not a DB field. Avoids N+1 queries
    # when accessing evaluation context names for many flags at once.
    _evaluation_tag_names: Optional[list[str]] = None

    # Cache projection: whether the flag backs an experiment, set by one bulk read after the flag read. It can be newer
    # than the flags, and the `connect_experiment_changed` receivers rebuild the caches after every experiment write.
    _has_experiment: Optional[bool] = None

    # The flag API sets this to the flag's experiments that are not deleted, loaded for all flags of a response in one
    # query. When it is not set, the serializer queries the experiments of each flag.
    _active_experiments: tuple["LinkedExperiment", ...]

    last_called_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last time this feature flag was called (from $feature_flag_called events)",
    )

    # Set on a replica: the flag in another project that this flag replicates. Flag evaluation never reads it,
    # so the flags cache and the local evaluation payload leave it out. db_index=False: the partial index in Meta
    # serves the SET_NULL update that a hard delete of a source runs, and a full index build would lock the table.
    # db_constraint=False keeps the migration off the locks on this table.
    replica_of = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+", db_constraint=False, db_index=False
    )
    # One stable ID per release condition, in the order of filters.groups. Only flags that replicate and their
    # replicas have it. It lives outside filters because the Terraform provider fails on unknown keys inside it,
    # and the flags cache and the local evaluation payload leave it out.
    condition_ids = ArrayField(models.CharField(max_length=36), null=True, blank=True)

    objects = FeatureFlagManager()  # type: ignore
    objects_including_soft_deleted: models.Manager["FeatureFlag"] = RootTeamManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["team", "key"], name="unique key for team"),
            # An archived flag must be disabled — keeps an archived flag from ever serving traffic,
            # regardless of which code path wrote it.
            models.CheckConstraint(condition=~Q(archived=True, active=True), name="archived_flag_must_be_disabled"),
        ]
        indexes = [
            # The hourly flag definitions v2 upkeep looks up the teams that hold a live config version 2 flag.
            # The planner uses the index only while its query repeats this condition.
            models.Index(
                fields=["team"],
                name="featureflag_live_v2_team_idx",
                condition=Q(**v2_config_lookup()) & ~Q(deleted=True),
            ),
            models.Index(
                fields=["replica_of"],
                name="featureflag_replica_of_idx",
                condition=Q(replica_of__isnull=False),
            ),
        ]
        db_table = "posthog_featureflag"

    def __str__(self):
        return f"{self.key} ({self.pk})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        # Management commands, seeders and project copies write through the ORM and skip FeatureFlagSerializer.
        # bulk_create, QuerySet.update and migrations do not call save(), so they skip this check.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # A caller may pass an iterator, which the membership test below would exhaust before Django reads it.
            update_fields = kwargs["update_fields"] = list(update_fields)
        if update_fields is None or "filters" in update_fields:
            self._require_string_variant_keys()
        super().save(*args, **kwargs)

    def _tombstone_suffix(self) -> str:
        # Soft-deleting a flag that's still referenced (e.g. by a stopped experiment)
        # renames its key to free the original for reuse. This is the single source of
        # truth for that suffix — both tombstoned_key() and key_without_tombstone() use it.
        return f":deleted:{self.id}"

    def tombstoned_key(self) -> str:
        # The key to store when soft-deleting this flag. The id keeps it unique while
        # freeing the original key for a new flag.
        return f"{self.key}{self._tombstone_suffix()}"

    def key_without_tombstone(self) -> str:
        # The original key, with the soft-delete tombstone stripped. Readers that need
        # the pre-deletion key (e.g. experiment query runners resolving historical
        # events) call this. Only strips when the flag is actually deleted, so a live
        # flag whose key coincidentally ends this way is left untouched.
        suffix = self._tombstone_suffix()
        if self.deleted and self.key.endswith(suffix):
            return self.key[: -len(suffix)]
        return self.key

    def clean(self) -> None:
        """Reject encrypted payloads on non-remote-config flags, and variants without a string key.

        Django does not invoke clean() from save(), so this fires only from
        admin and explicit full_clean() callers. The HTTP path is gated by
        FeatureFlagSerializer._validate_encrypted_payloads_require_remote_config.
        save() also refuses a variant without a string key that the stored row does not hold. The check here lets
        the admin show it as a form error.
        """
        super().clean()
        if self.has_encrypted_payloads and not self.is_remote_configuration:
            raise ValidationError("Encrypted payloads require the flag to be a remote configuration.")
        self._require_string_variant_keys()

    def _require_string_variant_keys(self) -> None:
        if not non_string_variants(self.filters):
            return
        stored = None
        if self.pk is not None:
            # A variant that the stored row already holds passes. A row that holds one therefore stays editable and
            # deletable.
            stored = (
                FeatureFlag.objects_including_soft_deleted.using(router.db_for_write(FeatureFlag, instance=self))
                .filter(pk=self.pk)
                .values_list("filters", flat=True)
                .first()
            )
        path = unheld_non_string_variant(self.filters, held=stored)
        if path is not None:
            raise ValidationError({"filters": f"{path} must be a string."})

    @classmethod
    def get_file_system_unfiled(cls, team: "Team", surface: str = DEFAULT_SURFACE) -> QuerySet["FeatureFlag"]:
        base_qs = cls.objects.filter(team=team, deleted=False)
        return cls._filter_unfiled_queryset(base_qs, team, type="feature_flag", ref_field="id", surface=surface)

    def get_file_system_representation(self) -> FileSystemRepresentation:
        return FileSystemRepresentation(
            base_folder=self._get_assigned_folder("Unfiled/Feature Flags"),
            type="feature_flag",  # sync with APIScopeObject in scopes.py
            ref=str(self.id),
            name=self.key or "Untitled",
            href=f"/feature-flags/{self.id}",
            meta={
                "created_at": str(self.created_at),
                "created_by": self.created_by_id,
            },
            should_delete=self.deleted,
        )

    def get_analytics_metadata(self) -> dict:
        try:
            self._v1_filters()
        except ConfigFormatError as exc:
            return {
                "feature_flag_id": self.id,
                "created_at": self.created_at,
                "config_format": exc.config_format.kind,
            }
        filter_count = sum(len(condition.get("properties", [])) for condition in self.conditions)
        variants_count = len(self.variants)
        payload_count = len(self._payloads)

        return {
            "feature_flag_id": self.id,
            "groups_count": len(self.conditions),
            "has_variants": variants_count > 0,
            "variants_count": variants_count,
            "has_filters": filter_count > 0,
            "has_rollout_percentage": any(condition.get("rollout_percentage") for condition in self.conditions),
            "condition_rollout_percentages": [condition.get("rollout_percentage") for condition in self.conditions],
            "filter_count": filter_count,
            "created_at": self.created_at,
            "aggregating_by_groups": self.aggregation_group_type_index is not None,
            "payload_count": payload_count,
        }

    def _v1_filters(self) -> dict:
        """The stored document when it is config version 1; any other format raises ``ConfigFormatError``.

        The accessors below read v1 keys. A document in another format must never reach
        them and be read as a flag with no conditions and no variants; callers that can
        meet such a row catch the error. ``get_filters()`` stays raw for readers that
        classify the document themselves.
        """
        filters = self.get_filters()
        require_v1_config(filters)
        return filters

    @property
    def conditions(self):
        "Each feature flag can have multiple conditions to match, they are OR-ed together."
        return self._v1_filters().get("groups", []) or []

    @property
    def has_feature_enrollment(self) -> bool:
        return bool(self._v1_filters().get("feature_enrollment", False))

    @property
    def holdout(self):
        return self._v1_filters().get("holdout", None)

    @property
    def early_exit(self) -> bool:
        "If True, evaluation stops at the first condition whose properties match, also when the user falls outside its rollout"
        return bool(self._v1_filters().get("early_exit", False))

    @property
    def _payloads(self):
        return self._v1_filters().get("payloads", {}) or {}

    def get_payload(self, match_val: str) -> Optional[object]:
        return self._payloads.get(match_val, None)

    @property
    def aggregation_group_type_index(self) -> Optional[GroupTypeIndex]:
        "If None, aggregating this feature flag by persons, otherwise by groups of given group_type_index"
        return self._v1_filters().get("aggregation_group_type_index", None)

    @property
    def variants(self):
        # :TRICKY: .get("multivariate", {}) returns "None" if the key is explicitly set to "null" inside json filters
        multivariate = self._v1_filters().get("multivariate", None)
        if isinstance(multivariate, dict):
            variants = multivariate.get("variants", None)
            if isinstance(variants, list):
                return variants
        return []

    @property
    def is_eligible_for_experiment(self) -> bool:
        try:
            return experiment_eligibility_error(self.variants) is None
        except ConfigFormatError:
            pass
        # A flag with rules backs an experiment through one of its experiment rules.
        try:
            variant_counts = experiment_rule_variant_counts(self.filters or {})
        except (ConfigFormatError, ExperimentRuleError):
            return False
        return any(experiment_variant_count_error(count) is None for count in variant_counts)

    @property
    def usage_dashboard_has_enriched_insights(self) -> bool:
        if not self.usage_dashboard:
            return False

        return any(
            ENRICHED_DASHBOARD_INSIGHT_IDENTIFIER in (tile.insight.name or "")
            for tile in self.usage_dashboard.tiles.all()
            if tile.insight
        )

    @property
    def evaluation_tag_names(self) -> list[str] | None:
        """
        Returns evaluation context names for this flag.

        Preferred source is the cache-populated list from Redis (set on instances
        as `_evaluation_tag_names`). If not present, falls back to the DB relation
        via `flag_evaluation_contexts` → `EvaluationContext.name`.
        """
        cached = getattr(self, "_evaluation_tag_names", None)
        if cached is not None:
            return cached

        try:
            return [
                ec.evaluation_context.name
                for ec in self.flag_evaluation_contexts.select_related("evaluation_context").all()
            ]
        except (AttributeError, DatabaseError):
            return None

    def get_filters(self) -> dict:
        return self.filters

    def get_cohort_ids(
        self,
        using_database: str = "default",
        seen_cohorts_cache: Optional[dict[int, CohortOrEmpty]] = None,
        sort_by_topological_order=False,
        stop_traversal_at_static: bool = False,
        invalid_cohort_ids: InvalidIds | None = None,
    ) -> list[int]:
        from products.cohorts.backend.models.util import get_all_cohort_dependencies, sort_cohorts_topologically

        if seen_cohorts_cache is None:
            seen_cohorts_cache = {}

        cohort_ids = set()
        # Unreadable formats raise. By default, v1 raises on a non-integer id. v2 skips it, as Rust does.
        config = decode_config(self.get_filters())
        if invalid_cohort_ids is None:
            invalid_cohort_ids = "raise" if isinstance(config, ConfigV1) else "skip"
        direct_ids = references(config, invalid_cohort_ids=invalid_cohort_ids).cohort_ids
        for cohort_id in direct_ids:
            try:
                if cohort_id in seen_cohorts_cache:
                    cohort: CohortOrEmpty = seen_cohorts_cache[cohort_id]
                    if not cohort:
                        continue
                else:
                    cohort = Cohort.objects.db_manager(using_database).get(
                        pk=cohort_id,
                        team__project_id=self.team.project_id,
                        deleted=False,
                    )
                    seen_cohorts_cache[cohort_id] = cohort

                cohort_ids.add(cohort.pk)
                cohort_ids.update(
                    [
                        dependency_cohort.pk
                        for dependency_cohort in get_all_cohort_dependencies(
                            cohort,
                            using_database=using_database,
                            seen_cohorts_cache=seen_cohorts_cache,
                            stop_traversal_at_static=stop_traversal_at_static,
                        )
                    ]
                )
            except Cohort.DoesNotExist:
                seen_cohorts_cache[cohort_id] = ""
                continue
        if sort_by_topological_order:
            return sort_cohorts_topologically(cohort_ids, seen_cohorts_cache)

        return list(cohort_ids)

    def scheduled_changes_dispatcher(
        self,
        payload: dict[str, Any],
        user: Optional[AbstractBaseUser] = None,
        scheduled_change_id: Optional[int] = None,
    ) -> None:
        from products.feature_flags.backend.facade.api import update_flag

        if "operation" not in payload or "value" not in payload:
            raise InvalidScheduledChange("Invalid payload")

        # An InvalidScheduledChange ends the schedule on its first failure. The same payload fails the same way on every retry.
        if payload["operation"] == "update_status":
            from rest_framework import serializers

            try:
                serializers.BooleanField().run_validation(payload["value"])
            except serializers.ValidationError:
                raise InvalidScheduledChange("Invalid payload: the value of update_status must be true or false")

        # Store scheduled change context on the instance for activity logging
        if scheduled_change_id is not None:
            self._scheduled_change_context = {"scheduled_change_id": scheduled_change_id}

        http_request = HttpRequest()
        # We kind of cheat here set the request user to the user who created the scheduled change
        # It's not the correct type, but it matches enough to get the job done
        http_request.user = user or self.created_by  # type: ignore
        http_request.method = "PATCH"  # This is a partial update, not a new creation

        # Apply-time-only validation for variant changes, before shaping the payload. The gate skips
        # these because an invalid change can't be approved into applying anyway; here they surface
        # as errors at fire time.
        if payload["operation"] == "update_variants":
            variant_data = payload["value"]
            if not isinstance(variant_data, dict):
                raise InvalidScheduledChange("Invalid payload: the value of update_variants must be an object")
            new_variants = variant_data.get("variants", [])
            new_payloads = variant_data.get("payloads", {})
            if not isinstance(new_variants, list) or not all(isinstance(variant, dict) for variant in new_variants):
                raise InvalidScheduledChange("Invalid payload: variants must be a list of objects")
            if new_payloads is not None and not isinstance(new_payloads, dict):
                raise InvalidScheduledChange("Invalid payload: payloads must be an object or null")
            # These mirror the flag serializer's variant rules, which the sweep would otherwise retry.
            for variant in new_variants:
                rollout = variant.get("rollout_percentage")
                if (
                    not isinstance(variant.get("key"), str)
                    or not isinstance(variant.get("name"), str | None)
                    or isinstance(rollout, bool)
                    or not isinstance(rollout, int | float)
                    or not 0 <= rollout <= 100
                ):
                    raise InvalidScheduledChange(
                        "Invalid payload: each variant needs a string key, a string or null name, "
                        "and a rollout_percentage between 0 and 100"
                    )

            # The flag API also rejects a reserved key that the stored flag already holds. That error is retried,
            # so only a reserved key that this payload supplies ends the schedule at once.
            held = set(variant_keys(self.filters))
            reserved = next((v["key"] for v in new_variants if is_reserved_variant_key(v["key"], held=held)), None)
            if reserved is not None:
                raise InvalidScheduledChange(f"Invalid payload: {reserved_variant_key_message(reserved)}")

            if new_variants:
                total_rollout = sum(variant.get("rollout_percentage", 0) for variant in new_variants)
                if not variant_rollout_sum_is_100(total_rollout):
                    raise InvalidScheduledChange(
                        f"Invalid variant rollout percentages: sum is "
                        f"{format_variant_rollout_sum(total_rollout)}, must be 100"
                    )

            new_variant_keys = {v.get("key") for v in new_variants}
            payload_keys = set(new_payloads.keys()) if new_payloads else set()

            # Only validate payload-variant key matching if both exist and are non-empty
            # Allow no payloads (for variants without payloads) or empty variants
            if payload_keys and new_variant_keys and not payload_keys.issubset(new_variant_keys):
                invalid_keys = payload_keys - new_variant_keys
                raise InvalidScheduledChange(f"Payload keys {invalid_keys} don't match variant keys {new_variant_keys}")

        # Shape the payload through the shared builder the approval gate also uses, so the applied
        # change is exactly the one the gate evaluated.
        serializer_data = build_scheduled_change_serializer_data(self, payload)
        if serializer_data is None:
            raise InvalidScheduledChange(f"Unrecognized operation: {payload['operation']}")

        from products.feature_flags.backend.api.feature_flag import SCHEDULED_FLAG_CHANGE_APPLY

        update_flag(
            self,
            serializer_data,
            team=self.team,
            user=http_request.user,
            request=http_request,
            serializer_context={SCHEDULED_FLAG_CHANGE_APPLY: True},
        )

    @property
    def uses_cohorts(self) -> bool:
        for condition in self.conditions:
            props = condition.get("properties") or []
            for prop in props:
                if prop.get("type") == "cohort":
                    return True
        return False


class FeatureFlagHashKeyOverride(models.Model):
    # Can't use a foreign key to feature_flag_key directly, since
    # the unique constraint is on (team_id+key), and not just key.
    # A standard id foreign key leads to INNER JOINs every time we want to get the key
    # and we only ever want to get the key.
    feature_flag_key = models.CharField(max_length=400)
    # DO_NOTHING: Person/Team deletion handled manually via FeatureFlagHashKeyOverride.objects.filter(...).delete()
    # in delete_bulky_postgres_data(). Django CASCADE doesn't work across separate databases.
    # db_constraint=False: No database FK constraint - FeatureFlagHashKeyOverride may live in separate database
    person = models.ForeignKey("posthog.Person", on_delete=models.DO_NOTHING, db_constraint=False, related_name="+")
    team = models.ForeignKey("posthog.Team", on_delete=models.DO_NOTHING, db_constraint=False, related_name="+")
    hash_key = models.CharField(max_length=400)

    class Meta:
        # migrations managed via rust/persons_migrations
        managed = False
        constraints = [
            models.UniqueConstraint(
                fields=["team", "person", "feature_flag_key"],
                name="Unique hash_key for a user/team/feature_flag combo",
            )
        ]
        db_table = "posthog_featureflaghashkeyoverride"


# DEPRECATED: This model is no longer used, but it's not deleted to avoid downtime
class FeatureFlagOverride(models.Model):
    feature_flag = models.ForeignKey("FeatureFlag", on_delete=models.CASCADE)
    user = models.ForeignKey("posthog.User", on_delete=models.CASCADE, related_name="+")
    override_value = models.JSONField()
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "feature_flag", "team"],
                name="unique feature flag for a user/team combo",
            )
        ]
        db_table = "posthog_featureflagoverride"


def get_feature_flags(
    team: "Team",
    exclude_encrypted_payloads: bool = False,
) -> list[FeatureFlag]:
    """
    Fetch FeatureFlag objects for a team.

    Evaluation tags are always aggregated using ArrayAgg for performance.
    This avoids N+1 queries when serializing flags with evaluation tags.

    Args:
        team: Team to get flags for
        exclude_encrypted_payloads: If True, exclude flags with
            has_encrypted_payloads=True. These flags can only be accessed
            via the /remote_config endpoint, which handles decryption.
            The model invariant guarantees has_encrypted_payloads implies
            is_remote_configuration, so this filter covers all encrypted flags.

    Returns:
        List of FeatureFlag model instances with evaluation tags pre-loaded
    """
    # Include disabled flags (active=False) so flag dependencies can reference them
    # and evaluate them as false, rather than raising DependencyNotFound errors.

    # Aggregate evaluation context names into a string array per flag in one query,
    # avoiding N+1 queries when serializing many flags.
    qs = FeatureFlag.objects.filter(team=team)

    # Use .exclude() (not .filter(=False)) so legacy rows with NULL
    # has_encrypted_payloads remain included, matching prior behavior.
    if exclude_encrypted_payloads:
        qs = qs.exclude(has_encrypted_payloads=True)

    qs = qs.annotate(
        evaluation_tag_names_agg=ArrayAgg(
            "flag_evaluation_contexts__evaluation_context__name",
            filter=Q(flag_evaluation_contexts__isnull=False),
            distinct=True,
        ),
    )

    all_feature_flags = list(qs)
    live_experiment_flag_ids = flag_ids_with_live_experiment([flag.pk for flag in all_feature_flags], using=qs.db)

    # Transfer the aggregated tag names to the _evaluation_tag_names attribute
    # so the serializer can access them without additional queries. This is a
    # cache projection pattern - we're storing derived data on the model instance
    # that will be serialized to cache.
    for _flag in all_feature_flags:
        try:
            _flag._evaluation_tag_names = getattr(_flag, "evaluation_tag_names_agg", None)
        except AttributeError:
            # evaluation_tag_names_agg field missing from aggregation query
            _flag._evaluation_tag_names = None
        _flag._has_experiment = _flag.pk in live_experiment_flag_ids

    return all_feature_flags


def serialize_feature_flags(flags: list[FeatureFlag]) -> list[dict[str, Any]]:
    """
    Serialize FeatureFlag objects to dictionary format.

    Args:
        flags: List of FeatureFlag instances to serialize

    Returns:
        List of serialized flag dictionaries
    """
    from products.feature_flags.backend.api.feature_flag import EvaluationFeatureFlagSerializer

    serialized_data = EvaluationFeatureFlagSerializer(flags, many=True).data
    return list(serialized_data)


class FeatureFlagDashboards(models.Model):
    feature_flag = models.ForeignKey("FeatureFlag", on_delete=models.CASCADE)
    dashboard = models.ForeignKey("dashboards.Dashboard", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["feature_flag", "dashboard"],
                name="unique feature flag for a dashboard",
            )
        ]
        db_table = "posthog_featureflagdashboards"
