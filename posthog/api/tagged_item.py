import dataclasses
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Optional, cast
from uuid import UUID

from django.db import models
from django.db.models import Prefetch, QuerySet, prefetch_related_objects

from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import response, serializers, status, viewsets
from rest_framework.request import Request
from rest_framework.viewsets import GenericViewSet

from posthog.api.pagination import BoundedLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.utils import action
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Tag, TaggedItem
from posthog.models.activity_logging.activity_log import (
    Change,
    Detail,
    LogActivityEntry,
    bulk_log_activity,
    defer_activity_log_events,
)
from posthog.models.tag import tag_assignment_transaction, tagify
from posthog.tag_management import delete_unused_tags

from products.access_control.backend.facade.user_access_control import access_level_satisfied_for_resource

if TYPE_CHECKING:
    from posthog.models.user import User


def set_tags_on_object(tags: list[str], obj: Any) -> list[TaggedItem]:
    """Set tags on a taggable object, creating/deleting TaggedItems as needed.

    This is the core tag-setting logic extracted for reuse across serializers
    and bulk operations. It leaves orphaned tags in place; use ``replace_tags_on_object``
    to also remove them.
    """
    with tag_assignment_transaction([obj.team_id]) as using:
        tagged_item_objects, _ = _set_tags_on_object(tags, obj, using=using)
        return tagged_item_objects


def replace_tags_on_object(tags: list[str], obj: Any) -> list[TaggedItem]:
    """Set tags on an object, then delete the removed tags that no other object uses."""
    with tag_assignment_transaction([obj.team_id]) as using:
        tagged_item_objects, removed_tag_ids = _set_tags_on_object(tags, obj, using=using)
        cleanup_orphan_tags(obj.team_id, removed_tag_ids)
        return tagged_item_objects


def _set_tags_on_object(tags: list[str], obj: Any, *, using: str) -> tuple[list[TaggedItem], set[UUID]]:
    """Set tags on an object and return its tagged items and the ids of the tags it lost."""
    # Concurrent transactions must insert shared tags in the same order to avoid deadlocks.
    deduped_tags = sorted({tagify(t) for t in tags})
    tagged_item_objects = []
    tagged_items = obj.tagged_items.using(using)

    for tag in deduped_tags:
        tag_instance, _ = Tag.objects.using(using).get_or_create(name=tag, team_id=obj.team_id)
        item = TaggedItem.for_content_object(tag_instance, obj)
        tagged_item_instance, _ = tagged_items.get_or_create(
            tag=tag_instance,
            content_type_id=item.content_type_id,
            object_id=item.object_id,
            object_uuid=item.object_uuid,
        )
        tagged_item_objects.append(tagged_item_instance)

    # Delete tags that are missing (use individual deletes to trigger activity logging)
    removed_tag_ids: set[UUID] = set()
    # Activity logging reads each deleted item's tag, its team and the tagged object.
    tagged_items_to_delete = (
        tagged_items.exclude(tag__name__in=deduped_tags)
        .select_related("tag__team")
        .prefetch_related("integer_object", "uuid_object")
    )
    for tagged_item in tagged_items_to_delete:
        removed_tag_ids.add(tagged_item.tag_id)
        tagged_item.delete(using=using)

    return tagged_item_objects, removed_tag_ids


def cleanup_orphan_tags(team_id: int, tag_ids: Collection[UUID]) -> None:
    """Delete the given tags if no TaggedItem references them any more.

    Only a removed TaggedItem can orphan a tag, so callers pass the ids of the tags they detached.
    A scan of every tag of the team is slow on teams with many tags.
    """
    delete_unused_tags(team_id, tag_ids)


def normalize_tag_names(tags: Iterable[str]) -> set[str]:
    """The tag names a request's raw strings resolve to, minus the blanks.

    ``tagify`` strips whitespace, so a payload of ``[""]`` or ``["  "]`` would otherwise reach
    ``Tag.objects.get_or_create`` and leave an empty tag that renders as nothing.
    """
    return {name for name in (tagify(tag) for tag in tags) if name}


def current_tag_names(obj: Any) -> set[str]:
    """The object's tags, preferring a ``prefetched_tags`` attribute over a fresh query."""
    tagged_items = obj.prefetched_tags if hasattr(obj, "prefetched_tags") else obj.tagged_items.select_related("tag")
    return {tagged_item.tag.name for tagged_item in tagged_items}


def resolve_bulk_tags(current_tags: set[str], tag_action: str, normalized_tags: set[str]) -> set[str]:
    """The tags an object ends up with after an add/remove/set bulk mutation."""
    if tag_action == "add":
        return current_tags | normalized_tags
    if tag_action == "remove":
        return current_tags - normalized_tags
    return set(normalized_tags)


@dataclasses.dataclass(frozen=True)
class BulkTagActivityContext:
    """Context needed to write an activity-log entry for each object mutated in bulk.

    ``scope`` is the resource's ``ActivityScope`` (e.g. ``"FeatureFlag"``) and ``activity`` is the
    verb its single-object update path uses ("updated" for flags/insights/dashboards, "changed" for
    event definitions), so a bulk entry matches what that path already writes. Passing this to
    ``apply_bulk_tag_changes`` makes the bulk path leave the same audit trail; omitting it preserves
    the old silent behavior.
    """

    scope: str
    user: "User"
    was_impersonated: bool
    activity: str


def apply_bulk_tag_changes(
    objects: Sequence,
    tag_action: str,
    tags: list[str],
    *,
    activity_context: Optional[BulkTagActivityContext] = None,
    validate: Callable[[Sequence, str, list[str]], None] | None = None,
    on_tags_changed: Callable[[Sequence], Mapping[Any, list[Change]]] | None = None,
) -> list[dict[str, Any]]:
    """Apply an add/remove/set tag mutation to each object and return a per-object result.

    Callers are responsible for team-scoping and access-checking ``objects`` first.
    Orphaned tags are cleaned up per affected team, since ``objects`` may span multiple teams
    when the caller scopes by project (e.g. event definitions across environments).

    When ``activity_context`` is provided, an activity-log entry carrying a ``tags`` diff is
    recorded for every object whose tags actually change, mirroring the single-object update path
    so the bulk endpoint leaves the same audit trail.

    ``on_tags_changed`` runs inside the tag transaction with the objects whose tags changed. The
    changes it returns for an object's id are added to that object's entry.
    """
    normalized_tags = normalize_tag_names(tags)
    updated: list[dict[str, Any]] = []
    removed_tag_ids_by_team: defaultdict[int, set[UUID]] = defaultdict(set)
    changed: list[tuple[Any, list[str], list[str]]] = []

    with tag_assignment_transaction([obj.team_id for obj in objects]) as using:
        for obj in objects:
            if hasattr(obj, "prefetched_tags"):
                del obj.prefetched_tags
        _prefetch_tags_for_instances(objects, using=using)
        if validate is not None:
            validate(objects, tag_action, tags)
        for obj in objects:
            current_tags = current_tag_names(obj)
            new_tags = resolve_bulk_tags(current_tags, tag_action, normalized_tags)

            _, removed_tag_ids = _set_tags_on_object(list(new_tags), obj, using=using)
            removed_tag_ids_by_team[obj.team_id] |= removed_tag_ids
            updated.append({"id": obj.id, "tags": sorted(new_tags)})

            if current_tags != new_tags:
                changed.append((obj, sorted(current_tags), sorted(new_tags)))

        for team_id, removed_tag_ids in removed_tag_ids_by_team.items():
            cleanup_orphan_tags(team_id, removed_tag_ids)

        extra_changes = on_tags_changed([obj for obj, _, _ in changed]) if on_tags_changed and changed else {}
        if activity_context is not None and changed:
            # Extra changes can be the only record of state that the hook wrote, such as a version
            # bump. The strict write runs inside the transaction, so its failure rolls back the edit.
            # The event publish waits for the commit, so it runs after the locks are released.
            with defer_activity_log_events():
                bulk_log_activity(
                    [
                        _bulk_tag_activity_entry(obj, before, after, activity_context, extra_changes.get(obj.id, []))
                        for obj, before, after in changed
                    ],
                    using=using,
                    strict=bool(extra_changes),
                )

    return updated


def _bulk_tag_activity_entry(
    obj: Any, before: list[str], after: list[str], context: BulkTagActivityContext, extra_changes: list[Change]
) -> LogActivityEntry:
    """Build an activity-log entry for a single bulk-tagged object.

    ``organization_id`` is left ``None`` (the team is enough to scope the entry, and ``objects``
    can span teams within a project), matching the single-object update path.
    """
    return LogActivityEntry(
        organization_id=None,
        team_id=obj.team_id,
        user=context.user,
        was_impersonated=context.was_impersonated,
        item_id=str(obj.id),
        scope=context.scope,
        activity=context.activity,
        detail=Detail(
            name=getattr(obj, "name", None) or getattr(obj, "key", None),
            # short_id is how insights are linked in the activity feed; None (and ignored) elsewhere.
            short_id=getattr(obj, "short_id", None),
            changes=[
                Change(type=context.scope, action="changed", field="tags", before=before, after=after),
                *extra_changes,
            ],
        ),
    )


class TaggedItemSerializerMixin(serializers.Serializer):
    """
    Serializer mixin that handles tags for objects.
    """

    tags = serializers.ListField(required=False)

    def _attempt_set_tags(self, tags, obj):
        if not obj or tags is None:
            # If the object hasn't been created yet, this method will be called again on the create method.
            return

        obj.prefetched_tags = replace_tags_on_object(tags, obj)

    def to_representation(self, obj):
        ret = super().to_representation(obj)
        if hasattr(obj, "prefetched_tags"):
            ret["tags"] = [p.tag.name for p in obj.prefetched_tags]
        elif obj.pk:
            ret["tags"] = list(obj.tagged_items.values_list("tag__name", flat=True)) if obj.tagged_items else []
        else:
            ret["tags"] = []
        return ret

    def create(self, validated_data):
        validated_data.pop("tags", None)
        instance = super().create(validated_data)
        self._attempt_set_tags(self.initial_data.get("tags"), instance)
        return instance

    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        self._attempt_set_tags(self.initial_data.get("tags"), instance)
        return instance


BULK_UPDATE_TAGS_MAX_IDS = 500
BULK_UPDATE_TAGS_MAX_TAGS = 100
TAG_NAME_MAX_LENGTH = 255  # Mirrors Tag.name's max_length
# One reason for both missing and inaccessible objects, so callers can't probe which
# restricted IDs exist by comparing skipped reasons.
BULK_UPDATE_TAGS_SKIPPED_REASON = "Not found or no edit access"
# Tags are written with a get_or_create per (object, tag), so ids × distinct tags is the unit of
# database work a single request can demand; bound the product, not just each list, or 500 ids
# with 100 tags each still turns one request into 50k writes.
BULK_UPDATE_TAGS_MAX_OPERATIONS = 10_000


class BulkUpdateTagsAction(models.TextChoices):
    ADD = "add", "add"
    REMOVE = "remove", "remove"
    SET = "set", "set"


class BulkUpdateTagsRequestSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(),
        allow_empty=False,
        max_length=BULK_UPDATE_TAGS_MAX_IDS,
        help_text="List of object IDs to update tags on.",
    )
    action = serializers.ChoiceField(
        choices=BulkUpdateTagsAction.choices,
        help_text="'add' merges with existing tags, 'remove' deletes specific tags, 'set' replaces all tags.",
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=TAG_NAME_MAX_LENGTH),
        max_length=BULK_UPDATE_TAGS_MAX_TAGS,
        help_text="Tag names to add, remove, or set (up to 100 per request, 255 characters each).",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["action"] in ("add", "remove") and not attrs.get("tags"):
            raise serializers.ValidationError({"tags": f"tags must not be empty for action '{attrs['action']}'."})
        distinct_tags = {tagify(tag) for tag in attrs.get("tags", [])}
        if len(attrs["ids"]) * len(distinct_tags) > BULK_UPDATE_TAGS_MAX_OPERATIONS:
            raise serializers.ValidationError(
                {
                    "tags": f"Too many changes in one request: ids × distinct tags must not exceed {BULK_UPDATE_TAGS_MAX_OPERATIONS}."
                }
            )
        return attrs


class BulkUpdateTagsItemSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    tags = serializers.ListField(child=serializers.CharField())


class BulkUpdateTagsErrorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reason = serializers.CharField()


class BulkUpdateTagsResponseSerializer(serializers.Serializer):
    updated = BulkUpdateTagsItemSerializer(many=True)
    skipped = BulkUpdateTagsErrorSerializer(many=True)


class BulkUpdateTagsUUIDRequestSerializer(BulkUpdateTagsRequestSerializer):
    """Variant of ``BulkUpdateTagsRequestSerializer`` for resources keyed by UUID (e.g. event definitions)."""

    ids = serializers.ListField(
        child=serializers.UUIDField(),
        allow_empty=False,
        max_length=BULK_UPDATE_TAGS_MAX_IDS,
        help_text="List of object UUIDs to update tags on.",
    )


class BulkUpdateTagsUUIDItemSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="UUID of the object whose tags were updated.")
    tags = serializers.ListField(
        child=serializers.CharField(),
        help_text="The object's full tag list after the update.",
    )


class BulkUpdateTagsUUIDErrorSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="UUID of the object that was skipped.")
    reason = serializers.CharField(help_text="Why the object was skipped, e.g. 'Not found or no edit access'.")


class BulkUpdateTagsUUIDResponseSerializer(serializers.Serializer):
    updated = BulkUpdateTagsUUIDItemSerializer(many=True, help_text="Objects whose tags were successfully updated.")
    skipped = BulkUpdateTagsUUIDErrorSerializer(many=True, help_text="Objects that were skipped, with a reason each.")


def _prefetch_tags_for_instances(instances: Sequence, *, using: str | None = None) -> None:
    """Manually prefetch tagged_items for a list of model instances.

    Handles RawQuerySet results that may have NULL PKs (e.g., from FULL OUTER JOINs)
    by only prefetching for instances with valid PKs and setting empty tags on the rest.
    Django 5 raises ValueError when unsaved instances are passed to related filters.
    """
    valid_instances = [obj for obj in instances if obj.pk is not None]
    null_pk_instances = [obj for obj in instances if obj.pk is None]

    if valid_instances:
        prefetch_related_objects(
            valid_instances,
            Prefetch(
                "tagged_items",
                queryset=TaggedItem.objects.using(using).select_related("tag"),
                to_attr="prefetched_tags",
            ),
        )

    for obj in null_pk_instances:
        obj.prefetched_tags = []


class TaggedItemViewSetMixin(viewsets.GenericViewSet):
    # Set to the resource's ActivityScope (e.g. "FeatureFlag") to record an activity-log entry per
    # object whose tags change via ``bulk_update_tags``. Left ``None`` for resources that don't log
    # bulk tag edits, which leaves their behavior unchanged.
    bulk_tag_activity_scope: Optional[str] = None

    # Request serializer for ``bulk_update_tags``. UUID-PK resources set the UUID variant and must
    # also override the action's OpenAPI schema via ``@extend_schema_view`` on the viewset class.
    bulk_update_tags_request_serializer_class: type[BulkUpdateTagsRequestSerializer] = BulkUpdateTagsRequestSerializer

    def _bulk_tag_activity_context(self) -> Optional[BulkTagActivityContext]:
        if not self.bulk_tag_activity_scope:
            return None
        return BulkTagActivityContext(
            scope=self.bulk_tag_activity_scope,
            user=cast("User", self.request.user),
            was_impersonated=is_impersonated(self.request),
            # Flags, insights, and dashboards log single-object updates under the "updated" verb.
            activity="updated",
        )

    def run_bulk_tag_edit[T](self, objects: Sequence, apply: Callable[[], T]) -> T:
        """Hook for resources that must lock their own rows around a bulk tag edit, or retry it.

        ``apply`` runs ``apply_bulk_tag_changes``. A lock taken before calling it comes before the
        team's tag advisory lock, which is the order a single-object save takes them in.
        """
        return apply()

    def on_bulk_tags_changed(self, objects: Sequence) -> Mapping[Any, list[Change]]:
        """Hook for resources that write more state when a bulk edit changes an object's tags.

        It runs inside the tag transaction, only for objects whose tags changed. Return extra activity
        changes keyed by object id. They are recorded only when ``bulk_tag_activity_scope`` is set.
        """
        return {}

    def validate_bulk_tag_changes(self, objects: Sequence, tag_action: str, tags: list[str]) -> None:
        """Hook for resources whose tags carry a rule the bulk path must honor.

        Raise ``serializers.ValidationError`` to reject the whole request. Rejecting beats skipping
        here: the bulk-tag form reports skipped objects as permission failures, so a rule-based skip
        would reach the user as the wrong reason.

        A viewset that reimplements ``bulk_update_tags`` must call this itself before
        ``apply_bulk_tag_changes``, or its resource silently opts out of its own rule.
        """

    def prefetch_tagged_items_if_available(self, queryset: QuerySet | models.query.RawQuerySet) -> QuerySet:
        if isinstance(queryset, models.query.RawQuerySet):
            return queryset  # type: ignore[return-value]  # ty: ignore[invalid-return-type]
        return queryset.prefetch_related(
            Prefetch(
                "tagged_items",
                queryset=TaggedItem.objects.select_related("tag"),
                to_attr="prefetched_tags",
            )
        )

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        queryset = super().filter_queryset(queryset)
        return self.prefetch_tagged_items_if_available(queryset)

    def paginate_queryset(self, queryset):
        page = super().paginate_queryset(queryset)
        # A list holds instances that raw statements already loaded, like a RawQuerySet.
        if page is not None and isinstance(queryset, models.query.RawQuerySet | list):
            _prefetch_tags_for_instances(page)
        return page

    @extend_schema(
        request=BulkUpdateTagsRequestSerializer,
        responses={200: BulkUpdateTagsResponseSerializer},
    )
    @action(methods=["POST"], detail=False)
    def bulk_update_tags(self, request: Request, **kwargs: Any) -> response.Response:
        """
        Bulk update tags on multiple objects.

        PAT access: this action has no ``required_scopes=`` on the decorator —
        inheriting viewsets must add ``"bulk_update_tags"`` to their
        ``scope_object_write_actions`` list to accept personal API keys.
        Without that opt-in, ``APIScopePermission`` rejects PAT requests with
        "This action does not support personal API key access". Done per-viewset
        so granting ``<scope>:write`` for one resource doesn't leak access to
        sibling resources that share this mixin.

        Accepts:
        - {"ids": [...], "action": "add"|"remove"|"set", "tags": ["tag1", "tag2"]}

        Actions:
        - "add": Add tags to existing tags on each object
        - "remove": Remove specific tags from each object
        - "set": Replace all tags on each object with the provided list
        """
        serializer = self.bulk_update_tags_request_serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        validated_ids: list[int | UUID] = validated["ids"]
        tag_action: str = validated["action"]
        tags: list[str] = validated["tags"]

        # Build queryset from the viewset's own queryset (inherits team/project scoping)
        queryset = self.get_queryset().filter(id__in=validated_ids)
        objects = list(queryset)

        # Access control: filter to only objects the user can edit
        scope_object = getattr(self, "scope_object", None)
        user_access_control = getattr(self, "user_access_control", None)

        editable_objects = []
        errors: list[dict[str, Any]] = []

        if not user_access_control or not scope_object:
            return response.Response(
                {"detail": "Bulk tag updates are not supported for this resource."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user_access_control.preload_object_access_controls(cast(list, objects))
        for obj in objects:
            user_access_level = user_access_control.get_user_access_level(obj)
            if user_access_level and access_level_satisfied_for_resource(scope_object, user_access_level, "editor"):
                editable_objects.append(obj)
            else:
                errors.append({"id": obj.id, "reason": BULK_UPDATE_TAGS_SKIPPED_REASON})

        # Track missing IDs
        found_ids = {obj.id for obj in objects}
        for obj_id in validated_ids:
            if obj_id not in found_ids:
                errors.append({"id": obj_id, "reason": BULK_UPDATE_TAGS_SKIPPED_REASON})

        updated = self.run_bulk_tag_edit(
            editable_objects,
            lambda: apply_bulk_tag_changes(
                editable_objects,
                tag_action,
                tags,
                activity_context=self._bulk_tag_activity_context(),
                validate=self.validate_bulk_tag_changes,
                on_tags_changed=self.on_bulk_tags_changed,
            ),
        )
        return response.Response({"updated": updated, "skipped": errors})


class TaggedItemSerializer(serializers.Serializer):
    tag = serializers.SerializerMethodField()

    def get_tag(self, obj: TaggedItem) -> str:
        return obj.tag.name


class TagOptionSerializer(serializers.Serializer):
    tag = serializers.CharField(source="name", read_only=True, help_text="Normalized tag name.")
    is_verified = serializers.BooleanField(read_only=True, help_text="Whether the tag is kept when unused.")


class TagPagination(BoundedLimitOffsetPagination):
    default_limit = 100
    max_limit = 100


class TaggedItemViewSet(TeamAndOrgViewSetMixin, GenericViewSet):
    scope_object = "INTERNAL"
    serializer_class = TaggedItemSerializer
    queryset = Tag.objects.none()

    @extend_schema(
        parameters=[
            OpenApiParameter("search", OpenApiTypes.STR, required=False),
            OpenApiParameter("limit", OpenApiTypes.INT, required=False),
            OpenApiParameter("offset", OpenApiTypes.INT, required=False),
        ]
    )
    def list(self, request: Request, *args: object, **kwargs: object) -> response.Response:
        tags = Tag.objects.filter(team=self.team).values_list("name", flat=True).distinct().order_by("name")
        search = request.query_params.get("search")

        if search is None:
            return response.Response(tags)

        if search:
            tags = tags.filter(name__icontains=search)

        paginator = TagPagination()
        page = paginator.paginate_queryset(tags, request, view=self)
        return paginator.get_paginated_response(page)

    @extend_schema(
        operation_id="tags_details_list",
        extensions={"x-product": "core"},
        parameters=[OpenApiParameter("search", OpenApiTypes.STR, required=False, description="Filter by tag name.")],
        responses=TagOptionSerializer(many=True),
    )
    @action(methods=["GET"], detail=False, serializer_class=TagOptionSerializer, pagination_class=TagPagination)
    def details(self, request: Request, **kwargs: object) -> response.Response:
        tags = Tag.objects.filter(team=self.team).order_by("name")
        if search := request.query_params.get("search"):
            tags = tags.filter(name__icontains=search)
        page = self.paginate_queryset(tags)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)
