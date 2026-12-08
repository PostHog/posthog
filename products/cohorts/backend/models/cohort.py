import re
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Optional, TypedDict, Union, cast
from uuid import UUID

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models, transaction
from django.db.models import Q, QuerySet
from django.db.models.expressions import F
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from clickhouse_driver.errors import ServerException

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.cluster import TOO_MANY_MUTATIONS
from posthog.clickhouse.query_tagging import Feature, tag_queries
from posthog.constants import PropertyOperatorType
from posthog.exceptions_capture import capture_exception
from posthog.helpers.batch_iterators import ArrayBatchIterator, BatchIterator, FunctionBatchIterator
from posthog.models.file_system.constants import DEFAULT_SURFACE
from posthog.models.file_system.file_system_mixin import FileSystemSyncMixin
from posthog.models.file_system.file_system_representation import FileSystemRepresentation
from posthog.models.person import Person
from posthog.models.person.util import get_person_by_uuid, get_person_ids_and_uuids_by_uuids
from posthog.models.property import Property, PropertyGroup
from posthog.models.property.parse import parse_property_group_data
from posthog.models.utils import RootTeamManager, RootTeamMixin, sane_repr
from posthog.personhog_client.caller_tag import personhog_caller_tag
from posthog.schema_enums import ProductKey
from posthog.settings.base_variables import TEST

from products.cohorts.backend.models.backfill import CohortBackfillKind
from products.cohorts.backend.models.leaf_shape import (
    FilterShapeHashes,
    extract_behavioral_leaf_shape_hash,
    extract_leaf_shape_hash,
    extract_person_composition_hash,
    extract_person_leaf_shape_hash,
)
from products.cohorts.backend.models.team_access import RealtimeCohortLevel
from products.cohorts.backend.parity.eligibility import structural_exclusion
from products.cohorts.backend.realtime_teams import is_processing_team, realtime_level, team_honors_readiness_stamps

if TYPE_CHECKING:
    from posthog.models.team import Team


class CohortKind(StrEnum):
    INTERNAL_TEST_USERS = "internal_test_users"


class CohortType(StrEnum):
    STATIC = "static"
    PERSON_PROPERTY = "person_property"
    BEHAVIORAL = "behavioral"
    REALTIME = "realtime"
    ANALYTICAL = "analytical"


class CohortPopulationMode(models.TextChoices):
    APPEND = "append", "Append"
    REPLACE = "replace", "Replace"


# Columns a static population owns while it runs or when recording a replace. Only the claim and the population itself write them.
STATIC_POPULATION_RUN_FIELDS = frozenset(
    {
        "is_calculating",
        "pending_population_mode",
        "population_marker",
        "population_claimed_at",
        "population_copy_started",
        "population_first_marker",
        "population_run_failed",
        "last_replace_marker",
        "last_replace_floor",
    }
)

PENDING_POPULATION_CLEARED: dict[str, Any] = {
    "pending_population_mode": None,
    "population_marker": None,
    "population_claimed_at": None,
    "population_copy_started": False,
    "population_first_marker": None,
    "population_run_failed": False,
}


class CohortConditionFlags(TypedDict):
    """Boolean flags describing which kinds of leaf conditions a cohort's filters contain,
    independent of `CohortType` (which is about realtime-evaluation eligibility, not filter shape)."""

    person_properties: bool
    behavioral: bool
    lifecycle: bool
    cohorts: bool


# Behavioral filter `value`s that represent lifecycle-style conditions (new/returning/dormant/
# resurrecting), matching the frontend's "Lifecycle" cohort filter section (BehavioralLifecycleType
# in frontend/src/types.ts) — distinct from plain event-count behavioral filters (performed_event,
# performed_event_multiple, performed_event_sequence).
LIFECYCLE_BEHAVIORAL_VALUES = frozenset(
    {
        "performed_event_first_time",
        "performed_event_regularly",
        "stopped_performing_event",
        "restarted_performing_event",
    }
)


# The empty string literal helps us determine when the cohort is invalid/deleted, when
# set in cohorts_cache
CohortOrEmpty = Union["Cohort", Literal[""], None]

# Maximum person count for a cohort to be eligible for real-time evaluation
# Cohorts with more than 20M persons cannot be real-time due to system limitations
REALTIME_COHORT_MAX_PERSON_COUNT = 20_000_000

logger = structlog.get_logger(__name__)

DEFAULT_COHORT_INSERT_BATCH_SIZE = 1000


class Group:
    def __init__(
        self,
        properties: Optional[dict[str, Any]] = None,
        action_id: Optional[int] = None,
        event_id: Optional[str] = None,
        days: Optional[int] = None,
        count: Optional[int] = None,
        count_operator: Optional[Literal["eq", "lte", "gte"]] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        label: Optional[str] = None,
    ):
        if not properties and not action_id and not event_id:
            raise ValueError("Cohort group needs properties or action_id or event_id")
        self.properties = properties
        self.action_id = action_id
        self.event_id = event_id
        self.label = label
        self.days = days
        self.count = count
        self.count_operator = count_operator
        self.start_date = start_date
        self.end_date = end_date

    def to_dict(self) -> dict[str, Any]:
        dup = self.__dict__.copy()
        dup["start_date"] = self.start_date.isoformat() if self.start_date else self.start_date
        dup["end_date"] = self.end_date.isoformat() if self.end_date else self.end_date
        return dup


class CohortManager(RootTeamManager):
    def create(self, *args: Any, **kwargs: Any):
        if kwargs.get("groups"):
            kwargs["groups"] = [Group(**group).to_dict() for group in kwargs["groups"]]
        cohort = super().create(*args, **kwargs)
        return cohort


# Fields that are updated during cohort recalculation. The save_fields lists
# in _safe_save_cohort_state must remain subsets of this set, otherwise the
# is_cohort_recalculation_only_save guard will incorrectly allow signal handlers to fire.
COHORT_RECALCULATION_FIELDS = (
    frozenset(
        {
            "is_calculating",
            "last_calculation",
            "errors_calculating",
            "last_error_at",
            "count",
            "last_import_total_count",
            "last_import_unmatched_count",
        }
    )
    | STATIC_POPULATION_RUN_FIELDS
)


# Written by turning realtime on or off, by the backfill finalizer, and by save() when an edit moves a
# shape hash. A save of a whole row read before one of those writes would put the old value back.
COHORT_REALTIME_SWITCH_FIELDS = (
    "realtime_enabled_at",
    "last_backfill_events_at",
    "last_backfill_person_properties_at",
    "last_realtime_cohort_calculation_at",
    "realtime_ready_notify_user_id",
)


class ImportResolution:
    """Accumulates matched and unmatched import IDs, deduplicated across batches."""

    def __init__(self) -> None:
        self.inputs: set[str] = set()
        self.matched_inputs: set[str] = set()

    def record(self, inputs: list[str], matched_inputs: set[str]) -> None:
        self.inputs.update(inputs)
        self.matched_inputs.update(matched_inputs)

    @property
    def total(self) -> int:
        return len(self.inputs)

    @property
    def unmatched(self) -> int:
        return len(self.inputs - self.matched_inputs)


def _normalize_uuid(value: Any) -> str:
    return str(UUID(str(value)))


def is_cohort_recalculation_only_save(kwargs: dict) -> bool:
    """Return True when a post_save signal was triggered only by recalculation bookkeeping fields."""
    update_fields = kwargs.get("update_fields")
    return update_fields is not None and COHORT_RECALCULATION_FIELDS.issuperset(update_fields)


class Cohort(FileSystemSyncMixin, RootTeamMixin, models.Model):
    name = models.CharField(max_length=400, null=True, blank=True)
    description = models.CharField(max_length=1000, blank=True)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE)
    deleted = models.BooleanField(default=False)
    filters = models.JSONField(
        null=True,
        blank=True,
        help_text="""Filters for the cohort. The `negation` field shown below is specific to
        cohort definitions (the inner sub-filters that build a cohort). Property filters used
        *outside* cohort definitions — e.g. on `team.test_account_filters`, insight filters, or
        feature flag conditions — must use `operator: "in"`/`"not_in"` for cohort exclusion and
        do NOT accept `negation`.

        Examples:

        # Behavioral filter (performed event)
        {
            "properties": {
                "type": "OR",
                "values": [{
                    "type": "OR",
                    "values": [{
                        "key": "address page viewed",
                        "type": "behavioral",
                        "value": "performed_event",
                        "negation": false,
                        "event_type": "events",
                        "time_value": "30",
                        "time_interval": "day"
                    }]
                }]
            }
        }

        # Person property filter
        {
            "properties": {
                "type": "OR",
                "values": [{
                    "type": "AND",
                    "values": [{
                        "key": "promoCodes",
                        "type": "person",
                        "value": ["1234567890"],
                        "negation": false,
                        "operator": "exact"
                    }]
                }]
            }
        }

        # Cohort filter (inner — within a cohort definition)
        {
            "properties": {
                "type": "OR",
                "values": [{
                    "type": "AND",
                    "values": [{
                        "key": "id",
                        "type": "cohort",
                        "value": 8814,
                        "negation": false
                    }]
                }]
            }
        }""",
    )
    query = models.JSONField(null=True, blank=True)
    people = models.ManyToManyField("posthog.Person", through="CohortPeople", related_name="+")  # type: models.ManyToManyField
    version = models.IntegerField(blank=True, null=True)
    pending_version = models.IntegerField(blank=True, null=True)
    count = models.IntegerField(blank=True, null=True)

    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, blank=True, null=True, related_name="+")
    created_at = models.DateTimeField(default=timezone.now, blank=True, null=True)

    is_calculating = models.BooleanField(default=False)
    last_calculation = models.DateTimeField(blank=True, null=True)
    last_calculation_duration_ms = models.IntegerField(blank=True, null=True)
    errors_calculating = models.IntegerField(default=0)
    last_error_at = models.DateTimeField(blank=True, null=True)
    last_backfill_person_properties_at = models.DateTimeField(blank=True, null=True)
    last_backfill_events_at = models.DateTimeField(blank=True, null=True)
    filters_shape_hash = models.CharField(max_length=64, null=True, blank=True)
    behavioral_filters_shape_hash = models.CharField(max_length=64, null=True, blank=True)
    person_filters_shape_hash = models.CharField(max_length=64, null=True, blank=True)
    last_realtime_cohort_calculation_at = models.DateTimeField(blank=True, null=True)
    # Null while realtime is off. The choice survives a save that makes the cohort ineligible, so the
    # pipeline loads a cohort only when it is both `realtime` and on.
    realtime_enabled_at = models.DateTimeField(blank=True, null=True)
    # The user who turned realtime on, until the finalizer tells them flags can target the cohort.
    realtime_ready_notify_user_id = models.BigIntegerField(null=True, blank=True)

    last_import_total_count = models.IntegerField(
        blank=True,
        null=True,
        help_text="Number of IDs supplied by the most recent static cohort import. Null if the cohort was never populated from a list of IDs.",
    )
    last_import_unmatched_count = models.IntegerField(
        blank=True,
        null=True,
        help_text="How many of the IDs in the most recent static cohort import matched no person, and so were not added to the cohort.",
    )
    pending_population_mode = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        choices=CohortPopulationMode.choices,
        help_text="How the claimed static population writes its matches: append adds them to the current members, and replace also removes the members the query no longer matches. Null when no population is pending.",
    )
    population_marker = models.DateTimeField(
        null=True,
        blank=True,
        help_text="ClickHouse _timestamp of the current replace attempt. Every attempt stores a newer value, and an attempt that finds a different value stored stops writing. Null until the current attempt mints its marker, and when no replace is pending.",
    )
    last_replace_marker = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Marker of the newest replace that finished. With last_replace_floor, appends and adds ignore the rows that replace removes while its ClickHouse delete is still applying. Null if no replace has finished.",
    )
    last_replace_floor = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Cutoff timestamp of the newest replace that finished, set to the claim time minus the clock-skew margin and capped at the marker. Rows before it, and rows written by earlier attempts, are ignored by appends and adds. Null if no replace has finished.",
    )
    population_claimed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the current static population was requested. A replace keeps members added from just before this time within the clock-skew margin. Null when no population is pending.",
    )
    population_copy_started = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether the current static cohort replace has started copying its own rows into Postgres. Kept across worker kills, so a sweep redispatch finishes the replace even if the flag is turned off, and Postgres isn't left half pruned.",
    )
    population_first_marker = models.DateTimeField(
        null=True,
        blank=True,
        help_text="ClickHouse _timestamp of the first attempt in the current replace run. Kept across retries and sweep redispatches so failed-attempt cleanup deletes only this run's rows.",
    )
    population_run_failed = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether the current static population already recorded a final failure, and only the cleanup of its ClickHouse rows is left. The stuck sweep then retries the cleanup and releases the cohort, and never runs the population again.",
    )

    is_static = models.BooleanField(default=False)
    kind = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        choices=[(kind.value, kind.value) for kind in CohortKind],
        help_text="System-defined cohort kind. Null for user-created cohorts.",
    )

    cohort_type = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        choices=[(cohort_type.value, cohort_type.value) for cohort_type in CohortType],
        help_text="Type of cohort based on filter complexity",
    )

    condition_type = models.JSONField(
        null=True,
        blank=True,
        help_text="Flags describing which kinds of conditions the cohort's filters contain: "
        "person_properties (property or person_metadata), behavioral, lifecycle (first-seen/regularly/"
        "stopped/restarted performing an event), and cohorts (nested cohort references). Null when the "
        "cohort has no filters to classify.",
    )

    # deprecated in favor of filters
    groups = models.JSONField(default=list)

    # Transient save() state, not columns: _maintain_filter_shape_hashes sets these so the post_save
    # backfill receivers, which get this same instance, can tell which leaf shapes the save moved.
    _leaf_shape_changed: bool = False
    _person_shape_changed: bool = False

    objects = CohortManager()  # type: ignore

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["team", "kind"],
                condition=models.Q(kind__isnull=False, deleted=False),
                name="unique_cohort_kind_per_team",
            ),
        ]
        indexes = [
            # Backs the default list ordering (filter by team, order by -created_at).
            models.Index(fields=["team", "-created_at"], name="cohort_team_created_idx"),
            # Backs `name__icontains` search (the cohort picker's server-side search).
            GinIndex(fields=["name"], name="cohort_name_trgm_idx", opclasses=["gin_trgm_ops"]),
            # Backs the stuck static cohort sweeps in posthog/tasks/calculate_cohort.py (order by created_at, limit N).
            # Their WHERE clause must imply the condition, or the planner skips the index.
            models.Index(
                fields=["created_at"],
                condition=Q(is_static=True, is_calculating=True, deleted=False),
                name="cohort_static_calculating_idx",
            ),
        ]
        db_table = "posthog_cohort"

    def __str__(self):
        return self.name or "Untitled cohort"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep `condition_type` derived from `filters` on every save, so any creation path
        (the cohorts API, management commands, or a direct `Cohort.objects.create(...)`)
        ends up with a consistent classification, not just the API serializer's flow.

        `cohort_type` isn't derived here — it's computed by the API serializer
        (`validate_filters_and_compute_realtime_support`) — so a direct `Cohort.objects.create(...)`
        gets a fresh `condition_type` but a stale/absent `cohort_type`."""
        # Intercept update_fields so _maintain_filter_shape_hashes can extend the frozen set.
        update_fields = kwargs.get("update_fields")
        if update_fields is None or "filters" in update_fields:
            self.condition_type = Cohort.compute_condition_type(self.filters)
            if update_fields is not None and "condition_type" not in update_fields:
                update_fields = [*update_fields, "condition_type"]

        kwargs["update_fields"] = self._maintain_filter_shape_hashes(update_fields)
        super().save(*args, **kwargs)

    def _maintain_filter_shape_hashes(self, update_fields: Iterable[str] | None) -> set[str] | None:
        """Maintain full, behavioral, and person filter-shape hashes."""
        self._leaf_shape_changed = False
        self._person_shape_changed = False
        maintained_update_fields = set(update_fields) if update_fields is not None else None
        try:
            if self.cohort_type != CohortType.REALTIME or self.is_static or self.deleted:
                return maintained_update_fields
            if maintained_update_fields is not None and "filters" not in maintained_update_fields:
                return maintained_update_fields
            # Read the row, not the cached snapshot: right after a grant, a stale snapshot would skip
            # the supersede for an edit while the uncached run creators already accept the team.
            if not self.team_id or not is_processing_team(self.team_id, fresh=True):
                return maintained_update_fields

            new_shape_hash = extract_leaf_shape_hash(self.filters)
            new_behavioral_shape_hash = extract_behavioral_leaf_shape_hash(self.filters)
            new_person_shape_hash = extract_person_leaf_shape_hash(self.filters)
            new_person_composition_hash = extract_person_composition_hash(self.filters)
            stored_shape_hash = self.__dict__.get("filters_shape_hash")
            stored_behavioral_shape_hash = self.__dict__.get("behavioral_filters_shape_hash")
            stored_person_shape_hash = self.__dict__.get("person_filters_shape_hash")
            previous_behavioral_shape_hash = stored_behavioral_shape_hash
            previous_person_shape_hash = stored_person_shape_hash
            previous_shape_hash = None
            previous_person_composition_hash = None
            previously_excluded = False

            holds_readiness_stamp = any(
                (
                    self.last_backfill_events_at,
                    self.last_backfill_person_properties_at,
                    self.last_realtime_cohort_calculation_at,
                )
            )

            if not self._state.adding:
                persisted_query = Cohort.objects.filter(id=self.pk, team_id=self.team_id)
                if (
                    stored_shape_hash is not None
                    and stored_behavioral_shape_hash is not None
                    and stored_person_shape_hash is not None
                    and holds_readiness_stamp
                ):
                    # Check equality in Postgres: a stale instance can overwrite a concurrent edit.
                    # Matching rows need no JSONB transfer or rehash; legacy hashes still fall through.
                    # A cohort without a stamp always reads the old filters. It can be leaving a
                    # structural exclusion that no shape hash records, such as a leaf missing its bytecode.
                    persisted_query = persisted_query.exclude(filters_shape_hash=new_shape_hash)
                persisted = persisted_query.values(
                    "filters",
                    "filters_shape_hash",
                    "behavioral_filters_shape_hash",
                    "person_filters_shape_hash",
                ).first()
                if persisted is not None:
                    # Kind hashes retain edits made while the cohort was outside realtime tracking.
                    # Recomputing those baselines from filters would lose that invalidation signal.
                    try:
                        previous_shape_hash = extract_leaf_shape_hash(persisted["filters"])
                        previous_person_composition_hash = extract_person_composition_hash(persisted["filters"])
                        previously_excluded = structural_exclusion(persisted["filters"]) is not None
                    except Exception:
                        # A malformed baseline must not disable invalidation for a valid replacement.
                        previous_shape_hash = None
                        previous_person_composition_hash = None
                    if stored_shape_hash is None:
                        stored_shape_hash = persisted["filters_shape_hash"]
                    if stored_behavioral_shape_hash is None:
                        stored_behavioral_shape_hash = persisted["behavioral_filters_shape_hash"]
                        try:
                            previous_behavioral_shape_hash = (
                                stored_behavioral_shape_hash
                                if stored_behavioral_shape_hash is not None
                                else extract_behavioral_leaf_shape_hash(persisted["filters"])
                            )
                        except Exception:
                            previous_behavioral_shape_hash = None
                    if stored_person_shape_hash is None:
                        stored_person_shape_hash = persisted["person_filters_shape_hash"]
                        try:
                            previous_person_shape_hash = (
                                stored_person_shape_hash
                                if stored_person_shape_hash is not None
                                else extract_person_leaf_shape_hash(persisted["filters"])
                            )
                        except Exception:
                            previous_person_shape_hash = None

            shape_hash_needs_update = stored_shape_hash != new_shape_hash
            behavioral_shape_hash_needs_update = stored_behavioral_shape_hash != new_behavioral_shape_hash
            person_shape_hash_needs_update = stored_person_shape_hash != new_person_shape_hash
            behavioral_shape_changed = (
                not self._state.adding and previous_behavioral_shape_hash != new_behavioral_shape_hash
            )
            person_shape_changed = not self._state.adding and previous_person_shape_hash != new_person_shape_hash

            current_shape = FilterShapeHashes(
                definition=new_shape_hash,
                behavioral=new_behavioral_shape_hash,
                person=new_person_shape_hash,
                person_composition=new_person_composition_hash,
            )
            previous_shape = FilterShapeHashes(
                definition=previous_shape_hash,
                behavioral=previous_behavioral_shape_hash,
                person=previous_person_shape_hash,
                person_composition=previous_person_composition_hash,
            )
            repair_kinds = current_shape.composition_repair_kinds(previous_shape, self.filters)
            behavioral_shape_changed |= "behavioral" in repair_kinds
            person_shape_changed |= "person_property" in repair_kinds
            excluded = (
                not self._state.adding
                and (previously_excluded or shape_hash_needs_update or holds_readiness_stamp)
                and structural_exclusion(self.filters) is not None
            )
            if (previously_excluded and not excluded) or (
                excluded and (shape_hash_needs_update or holds_readiness_stamp)
            ):
                # The stream processor does not maintain membership for a cohort that its own tree excludes.
                # The repair kinds above can miss an edit into or out of that state. A person hash that moves in
                # the same save suppresses the behavioral repair. An edit into it must null every stamp, because
                # the flags service routes on the events stamp alone. An edit out of it must rebuild both kinds,
                # because the exclusion cleared both stamps.
                behavioral_shape_changed = True
                person_shape_changed = True

            self.filters_shape_hash = new_shape_hash
            self.behavioral_filters_shape_hash = new_behavioral_shape_hash
            self.person_filters_shape_hash = new_person_shape_hash
            if behavioral_shape_changed:
                self.last_backfill_events_at = None
                self._leaf_shape_changed = True
            if person_shape_changed:
                self.last_backfill_person_properties_at = None
                self._person_shape_changed = True
            if behavioral_shape_changed or person_shape_changed:
                # This stamp vouches for the whole-cohort membership computation, so either
                # kind of leaf-shape change stales it, and nothing recomputes it on a
                # schedule to notice.
                self.last_realtime_cohort_calculation_at = None

            if maintained_update_fields is None:
                return None
            if shape_hash_needs_update:
                maintained_update_fields.add("filters_shape_hash")
            if behavioral_shape_hash_needs_update:
                maintained_update_fields.add("behavioral_filters_shape_hash")
            if person_shape_hash_needs_update:
                maintained_update_fields.add("person_filters_shape_hash")
            if behavioral_shape_changed:
                maintained_update_fields.add("last_backfill_events_at")
            if person_shape_changed:
                maintained_update_fields.add("last_backfill_person_properties_at")
            if behavioral_shape_changed or person_shape_changed:
                maintained_update_fields.add("last_realtime_cohort_calculation_at")
            return maintained_update_fields
        except Exception as error:
            logger.exception(
                "failed_to_maintain_cohort_behavioral_shape",
                cohort_id=self.pk,
                team_id=self.team_id,
                error=str(error),
            )
            return maintained_update_fields

    @classmethod
    def get_file_system_unfiled(cls, team: "Team", surface: str = DEFAULT_SURFACE) -> QuerySet["Cohort"]:
        base_qs = cls.objects.filter(team=team, deleted=False)
        return cls._filter_unfiled_queryset(base_qs, team, type="cohort", ref_field="id", surface=surface)

    def get_file_system_representation(self) -> FileSystemRepresentation:
        return FileSystemRepresentation(
            base_folder=self._get_assigned_folder("Unfiled/Cohorts"),
            type="cohort",  # sync with APIScopeObject in scopes.py
            ref=str(self.pk),
            name=self.name or "Untitled",
            href=f"/cohorts/{self.pk}",
            meta={
                "created_at": str(self.created_at),
                "created_by": self.created_by_id,
            },
            should_delete=self.deleted,
        )

    @staticmethod
    def _filter_leaves(filters: Optional[dict]) -> list[dict]:
        """Flatten a cohort filters dict into its leaf filter nodes, expanding AND/OR groups."""
        if not filters:
            return []
        properties = filters.get("properties")
        if not properties:
            return []

        leaves: list[dict] = []

        def _walk(node: Any) -> None:
            if not isinstance(node, dict):
                return
            node_type = node.get("type")
            if node_type in ("AND", "OR"):
                for child in node.get("values", []):
                    _walk(child)
            else:
                leaves.append(node)

        _walk(properties)
        return leaves

    @staticmethod
    def _filters_contain_type(filters: Optional[dict], filter_type: str) -> bool:
        """Check whether a cohort filters dict contains any leaf node of the given type."""
        return any(leaf.get("type") == filter_type for leaf in Cohort._filter_leaves(filters))

    def _has_filter_type(self, filter_type: str) -> bool:
        """Check whether the cohort's filter tree contains any leaf node of the given type."""
        return Cohort._filters_contain_type(self.filters, filter_type)

    @staticmethod
    def compute_condition_type(filters: Optional[dict]) -> Optional[CohortConditionFlags]:
        """Classify a cohort's filters by which kinds of leaf conditions they contain.

        `person` and `person_metadata` are both property-style conditions (the latter reads
        top-level persons-table columns instead of the properties JSON blob, but is not
        behavioral), so either sets the `person_properties` flag. Behavioral filters split into
        `lifecycle` (first-seen/regularly/stopped/restarted performing an event, matching the
        frontend's "Lifecycle" cohort filter section) and `behavioral` for everything else
        (performed_event, performed_event_multiple, performed_event_sequence, and their
        negations). `cohorts` flags nested cohort references.

        Returns None when the filters have no leaf conditions to classify (e.g. empty filters).
        """
        leaves = Cohort._filter_leaves(filters)
        if not leaves:
            return None

        return {
            "person_properties": any(leaf.get("type") in ("person", "person_metadata") for leaf in leaves),
            "behavioral": any(
                leaf.get("type") == "behavioral" and leaf.get("value") not in LIFECYCLE_BEHAVIORAL_VALUES
                for leaf in leaves
            ),
            "lifecycle": any(
                leaf.get("type") == "behavioral" and leaf.get("value") in LIFECYCLE_BEHAVIORAL_VALUES for leaf in leaves
            ),
            "cohorts": any(leaf.get("type") == "cohort" for leaf in leaves),
        }

    def _required_backfill_stamps(self) -> dict[str, Optional[datetime]]:
        """The backfill stamp each of this cohort's current filter kinds needs, keyed by that kind.

        The one place the filter-type-to-stamp mapping lives, so `is_flag_compatible`,
        `realtime_ready_at` and the realtime state resolver cannot drift apart. A third gated leaf
        kind added to one of them and not the others would let a cohort read as ready from a
        backfill its filters never needed.

        Empty when no filter type is recognized (empty filters, cohort-reference-only, and so on):
        the realtime evaluator has no leaf to key membership on, so stale stamps mean nothing.
        """
        stamps: dict[str, Optional[datetime]] = {}
        if self._has_filter_type("person") or self._has_filter_type("person_metadata"):
            stamps[CohortBackfillKind.PERSON_PROPERTY.value] = self.last_backfill_person_properties_at
        if self._has_filter_type("behavioral"):
            stamps[CohortBackfillKind.BEHAVIORAL.value] = self.last_backfill_events_at
        return stamps

    def pending_backfill_kinds(self) -> set[str]:
        return {kind for kind, stamp in self._required_backfill_stamps().items() if stamp is None}

    @property
    def is_flag_compatible(self) -> bool:
        """Whether this cohort can be used in feature flag targeting via cohort_membership lookups.

        Every backfill its current filters need has to have landed: person property and
        person_metadata filters need `last_backfill_person_properties_at`, behavioral event filters
        need `last_backfill_events_at`, and a cohort with both needs both.

        Stamps do not count on a team whose access row is below `serving`
        (`team_honors_readiness_stamps`). The pipeline stamps a `processing` team's cohorts, but the
        flags service reads no membership for it, and its users must not see realtime cohorts.
        """
        if self.cohort_type != CohortType.REALTIME or not self.realtime_enabled:
            return False

        stamps = self._required_backfill_stamps()
        if not stamps or any(stamp is None for stamp in stamps.values()):
            return False
        return team_honors_readiness_stamps(self.team_id)

    @property
    def realtime_enabled(self) -> bool:
        return self.realtime_enabled_at is not None

    @property
    def realtime_ready_at(self) -> Optional[datetime]:
        """When this cohort became targetable by feature flags, or None while it isn't.

        The later of the stamps `is_flag_compatible` gates on, and only those: a cohort can carry a
        stamp for a leaf kind its filters no longer use, and reporting that one would date the
        readiness to a backfill the current definition never needed.
        """
        if not self.is_flag_compatible:
            return None
        # `is_flag_compatible` has already proved every required stamp is set.
        return max(stamp for stamp in self._required_backfill_stamps().values() if stamp is not None)

    @property
    def properties(self) -> PropertyGroup:
        if self.filters:
            # Do not try simplifying properties at this stage. We'll let this happen at query time.
            return parse_property_group_data(self.filters.get("properties"))

        # convert deprecated groups to properties
        if self.groups:
            property_groups = []
            for group in self.groups:
                if group.get("properties"):
                    # KLUDGE: map 'event' to 'person' to handle faulty event type that
                    # used to be saved for old properties
                    # TODO: Remove once the event type is swapped over
                    props = group.get("properties")
                    if isinstance(props, list):
                        for prop in props:
                            if prop.get("type", "event") == "event":
                                prop["type"] = "person"
                    elif isinstance(props, dict) and "type" not in props and "values" not in props:
                        # these are old-old properties
                        # of the form {'key': 'value'}.
                        # It's implicit here that they're all event types
                        # so we convert them to a list
                        new_properties = []
                        for key, value in props.items():
                            new_properties.append({"key": key, "value": value, "type": "person"})

                        group["properties"] = new_properties

                    # Do not try simplifying properties at this stage. We'll let this happen at query time.
                    property_groups.append(parse_property_group_data(group.get("properties")))
                elif group.get("action_id") or group.get("event_id"):
                    key = group.get("action_id") or group.get("event_id")
                    event_type: Literal["actions", "events"] = "actions" if group.get("action_id") else "events"
                    try:
                        count = max(0, int(group.get("count") or 0))
                    except ValueError:
                        count = 0

                    property_groups.append(
                        PropertyGroup(
                            PropertyOperatorType.AND,
                            [
                                Property(
                                    key=key,
                                    type="behavioral",
                                    value="performed_event_multiple" if count else "performed_event",
                                    event_type=event_type,
                                    time_interval="day",
                                    time_value=group.get("days") or 365,
                                    operator=group.get("count_operator"),
                                    operator_value=count,
                                )
                            ],
                        )
                    )
                else:
                    # invalid state
                    return PropertyGroup(PropertyOperatorType.AND, cast(list[Property], []))

            return PropertyGroup(PropertyOperatorType.OR, property_groups)

        return PropertyGroup(PropertyOperatorType.AND, cast(list[Property], []))

    def get_analytics_metadata(self):
        level = realtime_level(self.team_id) if self.team_id else RealtimeCohortLevel.OFF
        return {
            "filters": self.properties.to_dict(),
            "name_length": len(self.name) if self.name else 0,
            "deleted": self.deleted,
            "is_static": self.is_static,
            # `cohort_type` is what the cohort was classified as at this moment: a later
            # calculation clears it when the cohort grows past the realtime member ceiling.
            "cohort_type": self.cohort_type,
            "condition_type": self.condition_type,
            # `cohort_type` reads `realtime` whenever the filters are realtime-eligible, on every
            # team. This reports the cohort's own switch, so a consumer can tell an eligible cohort
            # from one that realtime membership is maintained for.
            "realtime_enabled": self.realtime_enabled,
            # `processing` teams run the pipeline while their users see none of it, so adoption
            # counts only `serving`.
            "realtime_level": level.value,
        }

    def _safe_reset_calculating_state(self, completed_version: int) -> None:
        """
        Safely reset is_calculating flag only when it's appropriate.
        This prevents the flag from being reset while higher-version calculations are still running.

        Args:
            completed_version: The version that just completed calculating
        """
        # Use atomic update to safely check and reset is_calculating flag
        # Only reset if the completed version is >= the current pending_version
        Cohort.objects.filter(pk=self.pk, pending_version__lte=completed_version, is_calculating=True).update(
            is_calculating=False
        )

    def calculate_people_ch(
        self,
        pending_version: int,
        *,
        initiating_user_id: Optional[int] = None,
        will_retry: Optional[Callable[[Exception], bool]] = None,
    ) -> None:
        """
        Args:
            will_retry: Told the exception that just failed the recalculation, answers whether the
                caller will run it again. A pending retry leaves the cohort exactly as a still-running
                one looks: `is_calculating` set, `errors_calculating` and `last_error_at` untouched.
                Those fields gate the re-enqueue backoff and the `MAX_ERRORS_CALCULATING` cutoff, so
                the counter is charged once per failed episode rather than once per attempt, and the
                flag keeps the scheduler off the cohort meanwhile. Callers that auto-retry pass this;
                a caller that omits it is treated as one attempt per failure.
        """
        from products.cohorts.backend.models.util import recalculate_cohortpeople, save_recovery_bookkeeping

        logger.info(
            "cohort_calculation_started",
            id=self.pk,
            current_version=self.version,
            new_version=pending_version,
        )
        start_time = time.monotonic()

        cohort_type_cleared = False
        # Snapshot the current error count while the connection is healthy so the error-path
        # increment below is a concrete int, not an F() expression. save_recovery_bookkeeping
        # may replay the finally-save, and a replayed F("errors_calculating") + 1 would count a
        # single failure twice if the first write committed before the connection dropped.
        starting_errors_calculating = self.errors_calculating or 0
        retry_pending = False
        try:
            count = recalculate_cohortpeople(self, pending_version, initiating_user_id=initiating_user_id)
            self.count = count

            # Clear cohort_type if count exceeds the realtime threshold
            if self.cohort_type == CohortType.REALTIME and count and count > REALTIME_COHORT_MAX_PERSON_COUNT:
                self.cohort_type = None
                cohort_type_cleared = True

            # Update version inside the try block so it can't be skipped by finally exceptions.
            # Conditional filter preserves concurrency safety: lower versions don't overwrite higher ones.
            version_update_fields: dict[str, Any] = {"version": pending_version, "count": count}
            if cohort_type_cleared:
                version_update_fields["cohort_type"] = None
            Cohort.objects.filter(pk=self.pk).filter(Q(version__lt=pending_version) | Q(version__isnull=True)).update(
                **version_update_fields
            )

            self.last_calculation = timezone.now()
            self.errors_calculating = 0
            self.last_error_at = None
        except Exception as err:
            retry_pending = bool(will_retry and will_retry(err))
            if not retry_pending:
                self.errors_calculating = starting_errors_calculating + 1
                self.last_error_at = timezone.now()

            logger.warning(
                "cohort_calculation_failed",
                id=self.pk,
                current_version=self.version,
                new_version=pending_version,
                exc_info=True,
            )

            raise
        finally:
            # Save fields modified during calculation, but exclude is_calculating to prevent race
            # condition. Persist resiliently: a Postgres connection dropped mid-recalculation would
            # otherwise make this save fail with "connection is closed", masking the real error and
            # leaving the cohort stuck calculating (the reconnect also lets the is_calculating reset
            # below succeed).
            save_recovery_bookkeeping(
                lambda: self.save(
                    update_fields=["last_calculation", "errors_calculating", "last_error_at", "cohort_type"]
                ),
                cohort_id=self.pk,
                team_id=self.team_id,
            )
            # Only set is_calculating = False if this is the highest pending version. This prevents the
            # flag from being reset while other higher-version calculations are still running. Route it
            # through the same reconnect-and-retry: it is a bookkeeping write on the same connection, so
            # an unguarded failure here would mask the real error and leave is_calculating stuck True.
            #
            # A pending retry keeps the flag set, because it is the only thing holding the cohort out
            # of the scheduler's candidate queryset during the backoff window. Clearing it here while
            # the error counter is deliberately unstamped would let the scheduler enqueue a
            # superseding calculation within a minute, which bumps pending_version and no-ops the
            # retry - so a failing cohort would re-enter the queue every tick, never advance
            # errors_calculating, and never reach the MAX_ERRORS_CALCULATING cutoff. If the retry
            # never lands (worker death), reset_stuck_cohorts still recovers the flag.
            if not retry_pending:
                save_recovery_bookkeeping(
                    lambda: self._safe_reset_calculating_state(completed_version=pending_version),
                    cohort_id=self.pk,
                    team_id=self.team_id,
                )

        self.refresh_from_db()

        logger.info(
            "cohort_calculation_completed",
            id=self.pk,
            version=pending_version,
            duration=(time.monotonic() - start_time),
        )

    def insert_users_by_list(
        self,
        items: list[str],
        *,
        team_id: Optional[int] = None,
        batch_size: int = DEFAULT_COHORT_INSERT_BATCH_SIZE,
        raise_on_error: bool = False,
        import_resolution: ImportResolution | None = None,
    ) -> int:
        """
        Insert a list of users identified by their distinct ID into the cohort, for the given team.

        Args:
            items: List of distinct IDs of users to be inserted into the cohort.
            team_id: ID of the team for which to insert the users. Defaults to `self.team`, because of a lot of existing usage in tests.
            batch_size: Number of records to process in each batch. Defaults to 1000.
            raise_on_error: When True, a batch insert failure is re-raised and terminal cohort
                state is left for the caller to finalize, instead of being swallowed and
                recorded on the cohort here. Use when the caller must not treat a partial
                insert as success.
            import_resolution: Optional accumulator for deduplicated matched and unmatched IDs.
        """
        if team_id is None:
            team_id = self.team_id

        if TEST:
            from posthog.test.base import flush_persons_and_events

            # Make sure persons are created in tests before running this
            flush_persons_and_events()

        def create_uuid_batch(batch_index: int, batch_size: int) -> list[str]:
            from posthog.models.person.util import get_person_uuids_and_matched_distinct_ids

            start_idx = batch_index * batch_size
            end_idx = start_idx + batch_size
            batch_items = items[start_idx:end_idx]
            with personhog_caller_tag("cohorts/uuid-batch"):
                uuids, matched = get_person_uuids_and_matched_distinct_ids(team_id, batch_items)
            if import_resolution is not None:
                import_resolution.record(batch_items, matched)
            return uuids

        batch_iterator = FunctionBatchIterator(create_uuid_batch, batch_size=batch_size, max_items=len(items))
        return self._insert_users_list_with_batching(
            batch_iterator, insert_in_clickhouse=True, team_id=team_id, raise_on_error=raise_on_error
        )

    def insert_users_list_by_uuid(
        self,
        items: list[str],
        batchsize=DEFAULT_COHORT_INSERT_BATCH_SIZE,
        *,
        team_id: int,
        raise_on_error: bool = False,
        save_state: bool = True,
        import_resolution: ImportResolution | None = None,
    ) -> int:
        """
        Insert a list of users identified by their UUID into the cohort, for the given team.

        Args:
            items: List of user UUIDs to be inserted into the cohort.
            batchsize: Number of UUIDs to process in each batch.
            team_id: The ID of the team to which the cohort belongs.
            raise_on_error: When True, a batch insert failure is re-raised and terminal
                cohort state is left for the caller to finalize, instead of being swallowed
                and recorded on the cohort here. Use when the caller records its own
                success/failure outcome and must not treat a partial insert as success.
            save_state: When False, this call neither recomputes ``count`` nor saves the cohort's
                calculation state, and a batch insert failure is re-raised. The caller refreshes the
                count and saves the state. Use when the caller inserts in several calls and the
                cohort must stay calculating between them.
            import_resolution: Optional accumulator for deduplicated matched and unmatched UUIDs.

        Returns:
            The number of batches processed.
        """

        def insert_batch(batch: list[str]) -> None:
            matched = self._insert_batch_via_personhog(batch, True, team_id=team_id)
            if import_resolution is not None:
                import_resolution.record([_normalize_uuid(item) for item in batch], matched)

        batch_iterator = ArrayBatchIterator(items, batch_size=batchsize)
        return self._insert_users_list_with_batching(
            batch_iterator,
            insert_in_clickhouse=True,
            team_id=team_id,
            raise_on_error=raise_on_error,
            save_state=save_state,
            insert_batch=insert_batch,
        )

    def insert_users_list_by_id_uuid_pairs_skip_validation(
        self,
        items: list[tuple[int, str]],
        *,
        team_id: int,
        raise_on_error: bool = False,
    ) -> int:
        """
        Insert already-resolved (person_id, person_uuid) members into the cohort, for the given team.

        Skips the per-batch UUID → person id resolution that ``insert_users_list_by_uuid``
        performs — for callers that resolved the persons themselves (e.g. a validation pass over
        the same set) and must not pay for a second personhog lookup. Semantics otherwise match
        ``insert_users_list_by_uuid``, including ``raise_on_error``.

        The ``_skip_validation`` suffix is the tenant-isolation contract: pairs MUST come from a
        team-scoped personhog read for this same ``team_id`` (e.g.
        ``get_person_ids_and_uuids_by_uuids``). Nothing downstream re-validates person ownership —
        the InsertCohortMembers RPC is team-blind, and in the UUID path that validation happens
        implicitly in the resolve step this method skips.
        Wrong-team pairs would write inert membership rows (read paths join membership against
        the team's own persons, so foreign ids never match), but they are still a tenant-data
        integrity violation.

        Returns:
            The number of batches processed.
        """
        batch_iterator = ArrayBatchIterator(items, batch_size=DEFAULT_COHORT_INSERT_BATCH_SIZE)
        return self._insert_users_list_with_batching(
            batch_iterator,
            insert_in_clickhouse=True,
            team_id=team_id,
            raise_on_error=raise_on_error,
            insert_batch=lambda batch: self._insert_resolved_batch(batch, insert_in_clickhouse=True, team_id=team_id),
        )

    def insert_users_by_email(
        self,
        items: list[str],
        *,
        team_id: Optional[int] = None,
        batch_size: int = DEFAULT_COHORT_INSERT_BATCH_SIZE,
        email_property_key: str | None = None,
        raise_on_error: bool = False,
        import_resolution: ImportResolution | None = None,
    ) -> int:
        """
        Insert a list of users identified by their email address into the cohort, for the given team.
        Args:
            items: List of email addresses of users to be inserted into the cohort.
            team_id: ID of the team for which to insert the users. Defaults to `self.team`, because of a lot of existing usage in tests.
            batch_size: Number of records to process in each batch. Defaults to 1000.
            email_property_key: Accepted for backwards compatibility but ignored — all lookups
                                use the ClickHouse pmat_email materialized column.
            raise_on_error: When True, a batch insert failure is re-raised and terminal cohort
                state is left for the caller to finalize, instead of being swallowed and
                recorded on the cohort here. Use when the caller must not treat a partial
                insert as success.
            import_resolution: Optional accumulator for deduplicated matched and unmatched emails.
        """
        if team_id is None:
            team_id = self.team_id

        if TEST:
            from posthog.test.base import flush_persons_and_events

            # Make sure persons are created in tests before running this
            flush_persons_and_events()

        def create_uuid_batch(batch_index: int, batch_size: int) -> list[str]:
            start_idx = batch_index * batch_size
            end_idx = start_idx + batch_size
            batch_items = items[start_idx:end_idx]
            uuids, matched = self._get_uuids_for_emails_batch_ch(batch_items, team_id)
            if import_resolution is not None:
                import_resolution.record([email.strip().lower() for email in batch_items], matched)
            return uuids

        batch_iterator = FunctionBatchIterator(create_uuid_batch, batch_size=batch_size, max_items=len(items))
        return self._insert_users_list_with_batching(
            batch_iterator, insert_in_clickhouse=True, team_id=team_id, raise_on_error=raise_on_error
        )

    def _get_uuids_for_emails_batch_ch(self, emails: list[str], team_id: int) -> tuple[list[str], set[str]]:
        if not emails:
            return [], set()

        query = """
        SELECT person.id, argMax(person.pmat_email, person.version)
        FROM person
        WHERE person.team_id = %(team_id)s
          AND person.pmat_email IN %(emails)s
        GROUP BY person.id
        HAVING argMax(person.is_deleted, person.version) = 0
        SETTINGS optimize_aggregation_in_order = 1
        """

        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
        result = sync_execute(query, {"team_id": team_id, "emails": emails})
        return [str(row[0]) for row in result], {str(row[1]).strip().lower() for row in result}

    def insert_users_list_by_uuid_into_pg_only(
        self,
        items: list[str],
        team_id: int,
    ) -> int:
        """
        Insert users into Postgres cohortpeople table ONLY (not ClickHouse).
        This method exists solely to support syncing from ClickHouse to Postgres
        after cohort calculations. Do not use for normal cohort operations.

        Used by: insert_cohort_people_into_pg
        """

        batch_iterator = ArrayBatchIterator(items, batch_size=DEFAULT_COHORT_INSERT_BATCH_SIZE)
        return self._insert_users_list_with_batching(batch_iterator, insert_in_clickhouse=False, team_id=team_id)

    def _insert_users_list_with_batching(
        self,
        batch_iterator: BatchIterator[Any],
        insert_in_clickhouse: bool = False,
        *,
        team_id: int,
        raise_on_error: bool = False,
        save_state: bool = True,
        insert_batch: Callable[[list[Any]], None] | None = None,
    ) -> int:
        """
        Insert a list of users identified by their UUID into the cohort, for the given team.

        Args:
            batch_iterator: BatchIterator of user UUIDs to be inserted into the cohort.
            insert_in_clickhouse: Whether the data should also be inserted into ClickHouse.
            team_id: The ID of the team to which the cohort belongs.
            raise_on_error, save_state: See ``insert_users_list_by_uuid``.
            insert_batch: Override for the per-batch write. Defaults to resolving each batch of
                UUIDs via personhog and inserting (``_insert_batch_via_personhog``, which honors
                ``insert_in_clickhouse``); callers whose batches are not plain UUID lists supply
                a writer matching their item type.

        Returns:
            Number of batches processed.
        """

        def _resolve_and_insert_batch(batch: list[Any]) -> None:
            self._insert_batch_via_personhog(batch, insert_in_clickhouse, team_id=team_id)

        insert_batch = insert_batch or _resolve_and_insert_batch

        current_batch_index = -1
        processing_error = None
        try:
            for batch_index, batch in batch_iterator:
                current_batch_index = batch_index
                insert_batch(batch)

        except SoftTimeLimitExceeded as err:
            # Let a Celery soft-time-limit interruption propagate so the task's time limit
            # actually bounds the run. Swallowing it here (as the broad except below would)
            # leaves the caller's loop running past the limit, since Celery raises it once.
            # Record it as a processing error so the finally marks the run as failed
            # rather than a successful calculation.
            processing_error = err
            raise
        except Exception as err:
            processing_error = err
            # When the caller owns terminal-state finalization (raise_on_error or
            # save_state=False), surface the failure instead of swallowing it, so a partial
            # insert can't be recorded as success. The finally block below skips its own
            # error save in these modes.
            if settings.DEBUG or raise_on_error or not save_state:
                raise
            capture_exception(
                err,
                additional_properties={
                    "cohort_id": self.id,
                    "team_id": team_id,
                    "batch_index": current_batch_index,
                },
            )
        finally:
            if save_state:
                self._refresh_count(team_id=team_id)
                # In raise_on_error mode the caller finalizes cohort state on failure, so skip
                # the error save here to avoid double-counting errors_calculating.
                if processing_error is None or not raise_on_error:
                    self._safe_save_cohort_state(team_id=team_id, processing_error=processing_error)

        return current_batch_index + 1

    def _resolve_person_batch(self, batch: list[str], *, team_id: int) -> list[tuple[int, str]]:
        """Resolve person UUIDs to ``(person_id, person_uuid)`` pairs via personhog for this team."""
        with personhog_caller_tag("cohorts/static-insert"):
            return get_person_ids_and_uuids_by_uuids(team_id, batch)

    def _insert_batch_via_personhog(
        self,
        batch: list[str],
        insert_in_clickhouse: bool,
        *,
        team_id: int,
    ) -> set[str]:
        """Personhog path for inserting a single batch of cohort members.

        Resolves UUIDs → person IDs via personhog (field-masked — membership only needs
        id/uuid, not properties or distinct IDs), then writes the resolved batch.

        Returns the UUIDs that resolved to people in the team.
        """
        id_uuid_pairs = self._resolve_person_batch(batch, team_id=team_id)
        resolved = {_normalize_uuid(person_uuid) for _, person_uuid in id_uuid_pairs}
        self._insert_resolved_batch(id_uuid_pairs, insert_in_clickhouse=insert_in_clickhouse, team_id=team_id)
        return resolved

    def _insert_resolved_batch(
        self,
        id_uuid_pairs: list[tuple[int, str]],
        *,
        insert_in_clickhouse: bool,
        team_id: int,
    ) -> None:
        """Write a single batch of already-resolved (person_id, person_uuid) cohort members.

        Trusts the pairs — see the tenant-isolation contract on
        ``insert_users_list_by_id_uuid_pairs_skip_validation``. Calls the InsertCohortMembers RPC.
        Duplicates have to be kept out of person_static_cohort by the writer: the table's ORDER BY
        includes a per-row UUID, so ReplacingMergeTree never collapses repeated inserts. Hence both
        the within-batch dedup below and the existing-member check before the ClickHouse insert.
        """
        from posthog.models.person.sql import PERSON_STATIC_COHORT_TABLE

        from products.cohorts.backend.models.util import insert_cohort_members, insert_static_cohort
        from products.cohorts.backend.static_reconciliation import clear_static_cohort_member_removals

        if not id_uuid_pairs:
            return

        seen_uuids: set[str] = set()
        deduped_pairs: list[tuple[int, str]] = []
        for person_id, person_uuid in id_uuid_pairs:
            if person_uuid in seen_uuids:
                continue
            seen_uuids.add(person_uuid)
            deduped_pairs.append((person_id, person_uuid))

        person_ids = [person_id for person_id, _ in deduped_pairs]
        person_uuids = [person_uuid for _, person_uuid in deduped_pairs]

        if insert_in_clickhouse:
            # An explicit addition undoes an earlier removal, so a repair must not delete these members.
            clear_static_cohort_member_removals(cohort_id=self.pk, person_uuids=person_uuids)
            replace_in_flight = self.refresh_replace_state()
            # A replace in flight removes every member without a row at or after its marker, so a re-add
            # during it writes a fresh row even for an existing member, and the existing rows needn't be read.
            # Readers use DISTINCT, so the duplicate row is harmless.
            existing_uuids = (
                set()
                if replace_in_flight
                else self._get_existing_ch_member_uuids(person_uuids, team_id, PERSON_STATIC_COHORT_TABLE)
            )
            new_uuids = [UUID(u) for u in person_uuids if u not in existing_uuids]
            if new_uuids:
                # During a replace the row is a quorum write, so the prune's sequentially consistent read sees it
                # or fails. A buffered row could reach that replica too late, and the prune would then delete the
                # person from Postgres while the row kept them in ClickHouse.
                insert_static_cohort(new_uuids, self.pk, team_id=team_id, quorum=replace_in_flight)

        insert_cohort_members(team_id, self.pk, person_ids, self.version, _skip_ownership_check=True)

    def refresh_replace_state(self) -> bool:
        # Read from the database: the caller's instance may predate a claim or the finish of a prior replace.
        # Refreshing last_replace_marker and last_replace_floor here ensures the ClickHouse membership check ignores
        # lingering rows from a replace that finished after this instance was loaded.
        # Only pending_population_mode decides whether a replace is in flight, not is_calculating: the sweep
        # releases is_calculating before its redispatch starts, and an add in that gap must still write a fresh row.
        row = (
            Cohort.objects.filter(pk=self.pk)
            .values_list("pending_population_mode", "last_replace_marker", "last_replace_floor")
            .first()
        )
        if row is None:
            return False
        mode, self.last_replace_marker, self.last_replace_floor = row
        return mode == CohortPopulationMode.REPLACE

    def _get_existing_ch_member_uuids(
        self,
        person_uuids: list[str],
        team_id: int,
        table: str,
    ) -> set[str]:
        """Return the subset of person_uuids that already exist in the CH static cohort table."""
        from posthog.models.person.sql import static_cohort_membership_filter

        if not person_uuids:
            return set()
        tag_queries(product=ProductKey.COHORTS, feature=Feature.COHORT)
        # Rows a replace removes, or rows a failed first replace left before cleanup, can linger until ClickHouse
        # deletes them. They do not count as membership: an add that saw one would skip its insert, and lose the
        # person once the delete applied.
        membership_sql, membership_params = static_cohort_membership_filter(
            self.last_replace_marker, self.last_replace_floor
        )
        # nosemgrep: clickhouse-fstring-param-audit - table name from constant, values parameterized
        rows = sync_execute(
            f"SELECT person_id FROM {table} WHERE team_id = %(team_id)s AND cohort_id = %(cohort_id)s AND person_id IN %(person_uuids)s AND {membership_sql} GROUP BY person_id",
            {
                "team_id": team_id,
                "cohort_id": self.pk,
                "person_uuids": person_uuids,
                **membership_params,
            },
        )
        return {str(row[0]) for row in rows}

    def remove_user_by_uuid(self, user_uuid: str, *, team_id: int) -> bool:
        """
        Remove a user from the cohort by their UUID.

        This operation is idempotent - it succeeds even if the person wasn't in the cohort,
        to handle cases where ClickHouse and PostgreSQL data may be out of sync.

        Args:
            user_uuid: UUID of the user to be removed from the cohort.
            team_id: ID of the team to which the cohort belongs
        Returns:
            True if the person exists (removal attempted), False if the person doesn't exist.
        Raises:
            Exception: If removal fails due to database errors.
        """
        from products.cohorts.backend.models.util import (
            delete_cohort_member,
            get_static_cohort_size,
            is_person_in_cohort,
            remove_person_from_static_cohort,
        )
        from products.cohorts.backend.static_reconciliation import record_static_cohort_member_removal
        from products.cohorts.backend.tasks import remove_person_from_static_cohort_in_clickhouse

        try:
            # Only person.id/uuid are used (to resolve and remove the row), so skip the distinct-id fetch.
            with personhog_caller_tag("cohorts/static-remove"):
                person = get_person_by_uuid(team_id, str(user_uuid), distinct_id_limit=0)
            if person is None:
                raise Person.DoesNotExist

            # Check if person is in the cohort via personhog.
            is_member = is_person_in_cohort(team_id=team_id, person_id=person.id, cohort_id=self.id)

            # The ClickHouse delete is asynchronous, so the reconciliation must not copy the member back meanwhile.
            record_static_cohort_member_removal(cohort_id=self.id, person_id=person.id, person_uuid=str(person.uuid))

            # Delete from PostgreSQL first (source of truth), then ClickHouse.
            # This order ensures if PG delete fails, we don't create inverse inconsistency.
            if is_member:
                delete_cohort_member(team_id=team_id, cohort_id=self.id, person_id=person.id)
            else:
                # Person not in PG - this is expected when handling CH/PG sync issues
                logger.info(
                    "Removing person from cohort: not in PostgreSQL CohortPeople table",
                    cohort_id=self.id,
                    team_id=team_id,
                    user_uuid=user_uuid,
                )

            # Always attempt CH delete - it's idempotent and handles cases where
            # data exists in CH but not PG due to past sync issues
            try:
                remove_person_from_static_cohort(person.uuid, self.pk, team_id=team_id)
            except ServerException as err:
                # The table refuses a mutation while another is unfinished, so removals in quick succession
                # land here. Postgres no longer has the member, so retry the ClickHouse delete in the background.
                if err.code != TOO_MANY_MUTATIONS:
                    raise
                remove_person_from_static_cohort_in_clickhouse.delay(
                    team_id=team_id, cohort_id=self.id, person_id=person.id, person_uuid=str(person.uuid)
                )

            try:
                count = get_static_cohort_size(
                    cohort_id=self.id,
                    team_id=team_id,
                    consistency="strong",
                )
                self.count = count
                self.save(update_fields=["count"])
            except Exception as count_err:
                logger.exception(
                    "Failed to update cohort count after removal",
                    cohort_id=self.id,
                    team_id=team_id,
                )
                capture_exception(
                    count_err,
                    additional_properties={"cohort_id": self.id, "team_id": team_id},
                )

            return True

        except Person.DoesNotExist:
            return False
        except Exception as err:
            logger.exception(
                "Failed to remove user from cohort",
                cohort_id=self.id,
                team_id=team_id,
                user_uuid=user_uuid,
            )
            capture_exception(
                err,
                additional_properties={
                    "cohort_id": self.id,
                    "team_id": team_id,
                    "user_uuid": user_uuid,
                },
            )
            raise

    def to_dict(self) -> dict:
        from posthog.models.activity_logging.activity_log import common_field_exclusions, field_exclusions

        excluded_fields = field_exclusions.get("Cohort", []) + common_field_exclusions
        base_dict = {
            "id": self.pk,
            "name": self.name,
            "description": self.description,
            "team_id": self.team_id,
            "deleted": self.deleted,
            "filters": self.filters,
            "query": self.query,
            "groups": self.groups,
            "is_static": self.is_static,
            "cohort_type": self.cohort_type,
            "condition_type": self.condition_type,
            "realtime_enabled": self.realtime_enabled,
            "created_by_id": self.created_by_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "last_error_at": self.last_error_at.isoformat() if self.last_error_at else None,
        }
        return {k: v for k, v in base_dict.items() if k not in excluded_fields}

    def _refresh_count(self, *, team_id: int) -> None:
        """Recompute ``count`` on the instance from the stored members. A failure is logged, not raised."""
        from products.cohorts.backend.models.util import count_cohort_members

        try:
            self.count = count_cohort_members(cohort_id=self.id, team_id=self.team_id, consistency="strong")
        except Exception as count_err:
            # A failed count leaves the existing count unchanged. An old count is better than None.
            logger.exception(
                "Failed to calculate static cohort size",
                cohort_id=self.id,
                team_id=team_id,
            )
            capture_exception(
                count_err,
                additional_properties={"cohort_id": self.id, "team_id": team_id},
            )

    def calculation_state_update(self, *, processing_error: Any = None) -> dict[str, Any]:
        """The calculation-state columns written when a cohort calculation or population finishes."""
        if processing_error is None:
            return {
                "is_calculating": False,
                "last_calculation": timezone.now(),
                "errors_calculating": 0,
                "count": self.count,
            }
        return {
            "is_calculating": False,
            "errors_calculating": F("errors_calculating") + 1,
            "last_error_at": timezone.now(),
            "count": self.count,
        }

    def _safe_save_cohort_state(self, *, team_id: int, processing_error=None) -> None:
        """
        Save only the cohort's calculation-state fields with a single retry on failure.

        Only updates `is_calculating`, `count`, and either success fields
        (`last_calculation`, `errors_calculating`) or error fields
        (`errors_calculating`, `last_error_at`) — never the full model — so
        concurrent edits to other cohort fields are not overwritten.

        Args:
            team_id: Team ID for logging context
            processing_error: Error from processing, if any. Used to update error state.
        """
        state = self.calculation_state_update(processing_error=processing_error)
        for field, value in state.items():
            setattr(self, field, value)
        save_fields = list(state)
        try:
            self.save(update_fields=save_fields)
        except Exception as save_err:
            logger.exception("Failed to save cohort state", cohort_id=self.id, team_id=team_id)
            capture_exception(
                save_err,
                additional_properties={"cohort_id": self.id, "team_id": team_id},
            )

            # Single retry for transient issues
            try:
                self.save(update_fields=save_fields)
            except Exception:
                logger.exception(
                    "Failed to save cohort state on retry",
                    cohort_id=self.id,
                    team_id=team_id,
                )
                # If both attempts fail, the cohort may remain in an inconsistent state

    def enqueue_calculation(self, *, initiating_user=None) -> None:
        """
        Enqueue this cohort to be recalculated.

        Args:
            initiating_user (User): The user who initiated the calculation.
        """

        def trigger_calculation():
            from posthog.tasks.calculate_cohort import increment_version_and_enqueue_calculate_cohort

            increment_version_and_enqueue_calculate_cohort(self, initiating_user=initiating_user)

        transaction.on_commit(trigger_calculation)

    __repr__ = sane_repr("id", "name", "last_calculation")


INTERNAL_TEST_USERS_COHORT_NAME = "Internal / Test users"


def get_or_create_internal_test_users_cohort(
    team: "Team",
    initiating_user_email: str | None = None,
) -> "Cohort":
    """
    Get or create an 'Internal / Test users' cohort for the team.

    Contains users with $internal_or_test_user set to true, and optionally
    users whose email matches the creating user's domain (if not a generic provider).
    """
    from posthog.utils import GenericEmails

    existing = Cohort.objects.filter(team=team, kind=CohortKind.INTERNAL_TEST_USERS).first()
    if existing is not None:
        return existing

    # Always include the $internal_or_test_user property filter
    filter_groups: list[dict] = [
        {
            "type": "AND",
            "values": [
                {
                    "key": "$internal_or_test_user",
                    "type": "person",
                    "value": [True],
                    "operator": "exact",
                }
            ],
        }
    ]

    # Add email domain filter if the creating user has a non-generic domain.
    # The value is anchored to the end of the email: an unanchored "@acme.com" also matches
    # acme.com.br and acme.community, silently dropping real users from every insight. Anchoring costs
    # subdomain matches (eu.acme.com), which a team can widen itself.
    if initiating_user_email:
        generic_emails = GenericEmails()
        if not generic_emails.is_generic(initiating_user_email):
            match = re.search(r"@([\w.-]+)", initiating_user_email)
            if match:
                domain = match.group(1).lower()
                filter_groups.append(
                    {
                        "type": "AND",
                        "values": [
                            {
                                "key": "email",
                                "type": "person",
                                "value": f"@{domain}",
                                "operator": "ends_with",
                            }
                        ],
                    }
                )

    return Cohort.objects.create(
        team=team,
        name=INTERNAL_TEST_USERS_COHORT_NAME,
        description="People who are internal team members or test users. Used for filtering out internal traffic from analytics.",
        is_static=False,
        kind=CohortKind.INTERNAL_TEST_USERS,
        filters={
            "properties": {
                "type": "OR",
                "values": filter_groups,
            }
        },
    )


class CohortPeople(models.Model):
    id = models.BigAutoField(primary_key=True)
    cohort = models.ForeignKey("Cohort", on_delete=models.DO_NOTHING, db_constraint=False)
    person = models.ForeignKey("posthog.Person", on_delete=models.DO_NOTHING, db_constraint=False, related_name="+")
    version = models.IntegerField(blank=True, null=True)

    class Meta:
        # migrations managed via rust/persons_migrations
        managed = False
        indexes = [models.Index(fields=["cohort_id", "person_id"])]
        db_table = "posthog_cohortpeople"


@receiver(post_delete, sender=CohortPeople)
def cohort_people_changed(sender, instance: "CohortPeople", **kwargs):
    from products.cohorts.backend.models.util import get_static_cohort_size

    try:
        cohort_id = instance.cohort_id
        person_uuid = instance.person_id

        cohort = Cohort.objects.get(id=cohort_id)
        cohort.count = get_static_cohort_size(
            cohort_id=cohort.id,
            team_id=cohort.team_id,
            consistency="strong",
        )

        # Clear cohort_type if count exceeds the realtime threshold
        if cohort.cohort_type == CohortType.REALTIME and cohort.count > REALTIME_COHORT_MAX_PERSON_COUNT:
            cohort.cohort_type = None
            cohort.save(update_fields=["count", "cohort_type"])
            logger.info(
                "Cleared cohort_type for cohort exceeding realtime threshold",
                cohort_id=cohort_id,
                count=cohort.count,
                threshold=REALTIME_COHORT_MAX_PERSON_COUNT,
            )
        else:
            cohort.save(update_fields=["count"])

        logger.info(
            "Updated cohort count after CohortPeople change",
            cohort_id=cohort_id,
            person_uuid=person_uuid,
            new_count=cohort.count,
        )
    except Cohort.DoesNotExist:
        logger.warning("Attempted to update count for non-existent cohort", cohort_id=cohort_id)
    except Exception as e:
        logger.exception("Error updating cohort count", cohort_id=cohort_id, person_uuid=person_uuid)
        capture_exception(e)
