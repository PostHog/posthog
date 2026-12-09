"""Create/update/delete orchestration for endpoints.

``EndpointCrudService`` owns the write-path business rules: version creation on
query change, materialization transfer between versions, tag application, and
activity logging. The viewset only parses/validates the request and serializes
the result.
"""

import dataclasses
from typing import Union, cast

from django.db import transaction

import structlog
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.schema import EndpointRequest, HogQLQuery

from posthog.api.tagged_item import current_tag_names, replace_tags_on_object
from posthog.clickhouse.query_tagging import Product
from posthog.event_usage import report_user_action
from posthog.exceptions_capture import capture_exception
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import Change, Detail, changes_between, log_activity
from posthog.models.activity_logging.model_activity import owner_logs_tag_changes
from posthog.types import InsightQueryNode

from products.data_modeling.backend.facade.api import (
    HasDependentsError,
    MaterializationRunTrigger,
    delete_node_from_dag,
    materialize_saved_query,
)
from products.endpoints.backend.constants import DEFAULT_DATA_FRESHNESS_SECONDS
from products.endpoints.backend.logic.activity import EndpointContext
from products.endpoints.backend.logic.materialization import EndpointMaterializationService
from products.endpoints.backend.logic.materialization_dependencies import EndpointMaterializationDependencyService
from products.endpoints.backend.logic.validation import validate_bucket_overrides
from products.endpoints.backend.models import Endpoint, EndpointVersion
from products.endpoints.backend.rate_limit import clear_endpoint_materialization_cache

logger = structlog.get_logger(__name__)


def apply_tags(endpoint: Endpoint, tags: list[str] | None) -> Change | None:
    """Replace the endpoint's tags and return the change, or None when the tags did not change.

    No-op when tags is None (field omitted).
    """
    if tags is None:
        return None
    before = sorted(current_tag_names(endpoint))
    # `prefetched_tags` is a dynamic attribute populated by the TaggedItem prefetch / replace_tags_on_object;
    # it's not declared on the Endpoint model.
    with owner_logs_tag_changes():
        endpoint.prefetched_tags = replace_tags_on_object(tags, endpoint)  # type: ignore[attr-defined]
    after = sorted(tagged_item.tag.name for tagged_item in endpoint.prefetched_tags)  # type: ignore[attr-defined]
    if before == after:
        return None
    return Change(
        type="Endpoint",
        action="created" if not before else "changed",
        field="tags",
        before=before or None,
        after=after,
    )


@dataclasses.dataclass(frozen=True)
class EndpointUpdateResult:
    """Outcome of an update, with everything the viewset needs to build the response."""

    endpoint: Endpoint
    target_version: EndpointVersion
    version_targeted: bool
    materialization_error: str | None = None


class EndpointCrudService:
    """Write-path orchestration for endpoints."""

    def __init__(self, team: Team, request: Request):
        self.team = team
        self.request = request
        self.user = cast(User, request.user)
        self.materialization = EndpointMaterializationService(team, request)
        self.materialization_dependencies = EndpointMaterializationDependencyService(team.pk)

    def _log_activity(self, *, item_id: str, scope: str, activity: str, detail: Detail) -> None:
        log_activity(
            organization_id=self.team.organization_id,
            team_id=self.team.pk,
            user=self.user,
            was_impersonated=is_impersonated(self.request),
            item_id=item_id,
            scope=scope,
            activity=activity,
            detail=detail,
        )

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------

    def create(self, data: EndpointRequest) -> Endpoint:
        """Create an endpoint with its initial version. Assumes the payload is validated."""
        if Endpoint.objects.filter(team=self.team, name=data.name, deleted=False).exists():
            raise ValidationError({"name": "An endpoint with this name already exists for this team."})

        try:
            query_dict = cast(Union[HogQLQuery, InsightQueryNode], data.query).model_dump()

            # Column extraction hits ClickHouse — do it outside the transaction.
            columns = self._extract_columns(query_dict, data.name)

            # The endpoint and its initial version must exist together — a version-less
            # endpoint can't run and would squat on the name.
            with transaction.atomic():
                endpoint = Endpoint.objects.create(
                    team=self.team,
                    created_by=self.user,
                    name=cast(str, data.name),  # verified in validate_endpoint_request
                    is_active=data.is_active if data.is_active is not None else True,
                    current_version=1,
                    derived_from_insight=data.derived_from_insight,
                )
                version = EndpointVersion.objects.create(
                    endpoint=endpoint,
                    team=self.team,
                    version=1,
                    query=query_dict,
                    description=data.description or "",
                    cache_ttl_seconds=(
                        data.data_freshness_seconds
                        if data.data_freshness_seconds is not None
                        else DEFAULT_DATA_FRESHNESS_SECONDS
                    ),
                    optional_breakdown_properties=list(data.optional_breakdown_properties or []),
                    created_by=self.user,
                    columns=columns,
                )
                if data.is_materialized is True:
                    self.materialization.enable_materialization(
                        endpoint,
                        version,
                        version.data_freshness_seconds,
                        bucket_overrides=data.bucket_overrides,
                    )

            tags_change = apply_tags(endpoint, data.tags)

            self._log_activity(
                item_id=str(endpoint.id),
                scope="Endpoint",
                activity="created",
                detail=Detail(name=endpoint.name, changes=[tags_change] if tags_change else None),
            )

            report_user_action(
                user=self.user,
                event="endpoint created",
                properties={
                    "endpoint_id": str(endpoint.id),
                    "endpoint_name": endpoint.name,
                    "query_kind": query_dict.get("kind") if isinstance(query_dict, dict) else None,
                },
                team=self.team,
                request=self.request,
            )

            return endpoint

        except (APIException, ValidationError):
            raise
        except Exception as e:
            capture_exception(
                e,
                {
                    "product": Product.ENDPOINTS,
                    "team_id": self.team.pk,
                    "endpoint_name": data.name,
                },
            )
            raise ValidationError("Failed to create endpoint.")

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------

    def update(
        self,
        endpoint: Endpoint,
        data: EndpointRequest,
        raw_data: dict,
        version_number: int | None = None,
    ) -> EndpointUpdateResult:
        """Update an endpoint, creating a new version when the query changes.

        When version_number is provided, updates target that specific version
        (and query changes are rejected). ``raw_data`` is the unparsed request
        payload, needed to distinguish omitted fields from explicit nulls.
        """
        endpoint_before_update = Endpoint.objects.get(pk=endpoint.id)

        target_version_override = self._resolve_target_version_override(endpoint, data, version_number)
        version_targeted = target_version_override is not None

        step = "start"
        try:
            current_version = endpoint.get_version()
            # get_version raises when no versions exist, so target_version is never None.
            target_version = target_version_override or current_version
            version_before_update = EndpointVersion.objects.get(pk=target_version.pk)
            previous_data_freshness_seconds = version_before_update.data_freshness_seconds
            was_materialized = current_version.saved_query_id is not None

            # Before any write, so a refused update leaves the endpoint as it was.
            self._check_disable_breaks_no_reader(endpoint, data, target_version, version_targeted)

            changed_query = self._changed_query(endpoint, data)
            new_version_columns = (
                self._extract_columns(changed_query, endpoint.name) if changed_query is not None else None
            )

            # A rejected enable must also roll back changes to the direct query cache duration.
            with transaction.atomic():
                step = "endpoint_activation"
                # Endpoint-level activation only — deactivating a single version must never
                # touch the endpoint or the current version's materialization.
                if data.is_active is not None and not version_targeted:
                    endpoint.is_active = data.is_active
                endpoint.save()
                if not version_targeted and not endpoint.is_active:
                    # A deactivated endpoint serves no version, so none should keep a
                    # materialization schedule running — tear down every materialized
                    # version, not just the current one.
                    for materialized_version in endpoint.versions.filter(saved_query__isnull=False):
                        self.materialization.disable_materialization(endpoint, materialized_version)
                    # target_version was loaded before the teardown and still points at the removed saved
                    # query, which would make the freshness write below skip the direct query cache duration.
                    target_version.refresh_from_db()
                if data.is_active is not None and not version_targeted:
                    # Activation affects throttle classification — force a lazy re-check.
                    self._clear_materialization_cache_on_commit(endpoint)

                step = "versioning"
                target_version, version_was_created, old_bucket_overrides = self._apply_query_change(
                    endpoint, changed_query, new_version_columns, target_version, was_materialized
                )

                step = "version_fields"
                self._apply_version_field_updates(endpoint, target_version, data, raw_data, version_targeted)

                step = "materialization"
                materialization_error = self._reconcile_materialization(
                    endpoint,
                    data,
                    raw_data,
                    target_version,
                    version_targeted,
                    was_materialized=was_materialized,
                    version_was_created=version_was_created,
                    old_bucket_overrides=old_bucket_overrides,
                )

            step = "tags_and_activity"
            tags_change = apply_tags(endpoint, data.tags)
            self._log_update_activity(
                endpoint,
                endpoint_before_update,
                target_version,
                version_before_update,
                version_was_created,
                previous_data_freshness_seconds,
                tags_change,
            )

            return EndpointUpdateResult(
                endpoint=endpoint,
                target_version=target_version,
                version_targeted=version_targeted,
                materialization_error=materialization_error,
            )

        except (APIException, ValidationError, HasDependentsError):
            raise
        except Exception as e:
            current_version = endpoint.get_version()
            capture_exception(
                e,
                {
                    "product": Product.ENDPOINTS,
                    "team_id": self.team.pk,
                    "endpoint_id": endpoint.id,
                    "saved_query_id": current_version.saved_query.id if current_version.saved_query else None,
                    "update_step": step,
                },
            )
            raise ValidationError("Failed to update endpoint.")

    def _resolve_target_version_override(
        self, endpoint: Endpoint, data: EndpointRequest, version_number: int | None
    ) -> EndpointVersion | None:
        if version_number is None:
            return None
        try:
            target_version_override = endpoint.get_version(version_number)
        except EndpointVersion.DoesNotExist:
            raise ValidationError({"version": f"Version {version_number} not found for this endpoint."})
        if data.query is not None:
            raise ValidationError(
                {"query": "Cannot change query when targeting a specific version. Query changes create a new version."}
            )
        return target_version_override

    def _check_disable_breaks_no_reader(
        self,
        endpoint: Endpoint,
        data: EndpointRequest,
        target_version: EndpointVersion,
        version_targeted: bool,
    ) -> None:
        """Raise HasDependentsError if the update would disable a saved query that other queries read.

        Disabling soft-deletes the saved query, so every view or endpoint that selects from it fails.
        Mirrors the disable decisions in `update` and `_reconcile_materialization`.
        """
        versions_to_disable: list[EndpointVersion] = []
        if version_targeted:
            if data.is_active is False or data.is_materialized is False:
                versions_to_disable = [target_version]
        elif data.is_active is False or (data.is_active is None and not endpoint.is_active):
            versions_to_disable = list(endpoint.versions.filter(saved_query__isnull=False))
        elif data.is_materialized is False and (
            data.query is None or not endpoint.has_query_changed(data.query.model_dump())
        ):
            versions_to_disable = [target_version]

        for version in versions_to_disable:
            self.materialization_dependencies.check_deletable(version)

    def _extract_columns(self, query_dict: dict, endpoint_name: str | None) -> list[dict] | None:
        try:
            return EndpointVersion.extract_columns(query_dict, team_id=self.team.pk)
        except Exception as e:
            capture_exception(
                e,
                {"product": Product.ENDPOINTS, "team_id": self.team.pk, "endpoint_name": endpoint_name},
            )
            return None

    def _changed_query(self, endpoint: Endpoint, data: EndpointRequest) -> dict | None:
        if data.query is None:
            return None
        new_query_dict = data.query.model_dump()
        return new_query_dict if endpoint.has_query_changed(new_query_dict) else None

    def _clear_materialization_cache_on_commit(self, endpoint: Endpoint) -> None:
        endpoint_name = endpoint.name
        transaction.on_commit(
            lambda: clear_endpoint_materialization_cache(self.team.pk, endpoint_name),
            robust=True,
        )

    def _apply_query_change(
        self,
        endpoint: Endpoint,
        changed_query: dict | None,
        columns: list[dict] | None,
        target_version: EndpointVersion,
        was_materialized: bool,
    ) -> tuple[EndpointVersion, bool, dict[str, str] | None]:
        """Create a new version when the query changed. Returns (target_version, created, old_bucket_overrides)."""
        if changed_query is None:
            return target_version, False, None

        # Preserve bucketing across the version bump so materialization transfers cleanly.
        old_bucket_overrides = target_version.bucket_overrides if was_materialized else None
        new_version = endpoint.create_new_version(query=changed_query, user=self.user, columns=columns)
        # The "current" version changed — its cached throttle readiness no longer applies.
        self._clear_materialization_cache_on_commit(endpoint)
        return new_version, True, old_bucket_overrides

    def _apply_version_field_updates(
        self,
        endpoint: Endpoint,
        target_version: EndpointVersion,
        data: EndpointRequest,
        raw_data: dict,
        version_targeted: bool,
    ) -> None:
        update_fields = []
        if data.description is not None:
            target_version.description = data.description
            update_fields.append("description")
        if "data_freshness_seconds" in raw_data and target_version.saved_query_id is None:
            target_version.cache_ttl_seconds = (
                data.data_freshness_seconds
                if data.data_freshness_seconds is not None
                else DEFAULT_DATA_FRESHNESS_SECONDS
            )
            update_fields.append("cache_ttl_seconds")
        if "optional_breakdown_properties" in raw_data:
            target_version.optional_breakdown_properties = list(data.optional_breakdown_properties or [])
            update_fields.append("optional_breakdown_properties")
        # When targeting a specific version, is_active updates the version
        if data.is_active is not None and version_targeted:
            target_version.is_active = data.is_active
            update_fields.append("is_active")
        if update_fields:
            update_fields.append("updated_at")
            target_version.save(update_fields=update_fields)
        if {"cache_ttl_seconds", "optional_breakdown_properties"} & set(update_fields):
            # Both fields are part of the cached serving snapshot the throttle classifies from.
            transaction.on_commit(
                lambda: clear_endpoint_materialization_cache(
                    self.team.pk, endpoint.name, versions=[target_version.version]
                ),
                robust=True,
            )

    def _reconcile_materialization(
        self,
        endpoint: Endpoint,
        data: EndpointRequest,
        raw_data: dict,
        target_version: EndpointVersion,
        version_targeted: bool,
        *,
        was_materialized: bool,
        version_was_created: bool,
        old_bucket_overrides: dict[str, str] | None,
    ) -> str | None:
        """Bring the target version's materialization in line with the request.

        Returns a materialization error message when enabling failed after a new
        version was already committed (the update itself still succeeds).
        """
        target_version.refresh_from_db(from_queryset=EndpointVersion.objects.select_for_update(no_key=True))
        requested_freshness = (
            (data.data_freshness_seconds if data.data_freshness_seconds is not None else DEFAULT_DATA_FRESHNESS_SECONDS)
            if "data_freshness_seconds" in raw_data
            else None
        )
        if version_targeted and not target_version.is_active:
            # Deactivating a version: tear down its own materialization, never enable.
            # Checked before the endpoint-active guard so this holds even on an inactive endpoint.
            if target_version.saved_query_id is not None:
                self.materialization.disable_materialization(
                    endpoint, target_version, cache_ttl_seconds=requested_freshness
                )
            return None

        if not endpoint.is_active:
            # Endpoint-level deactivation already tore down every version's materialization.
            return None

        # When targeting a specific version, check that version's materialization state.
        # Otherwise use the pre-update state so materialization transfers across a version bump.
        check_was_materialized = target_version.saved_query_id is not None if version_targeted else was_materialized

        should_enable = data.is_materialized is True or (data.is_materialized is None and check_was_materialized)
        if data.is_materialized is False:
            self.materialization.disable_materialization(
                endpoint, target_version, cache_ttl_seconds=requested_freshness
            )
            return None
        if not should_enable:
            return None

        stored_bucket_overrides = target_version.bucket_overrides
        bucket_overrides = raw_data.get("bucket_overrides")
        if bucket_overrides is None and version_was_created:
            bucket_overrides = old_bucket_overrides
        elif "bucket_overrides" not in raw_data and target_version.saved_query_id is not None:
            bucket_overrides = stored_bucket_overrides
        validate_bucket_overrides(bucket_overrides)
        stored_freshness = target_version.declared_freshness_seconds
        keeps_the_materialization = (
            stored_freshness is not None
            and not version_was_created
            and requested_freshness in (None, stored_freshness)
            and bucket_overrides == stored_bucket_overrides
        )

        try:
            self.materialization.enable_materialization(
                endpoint,
                target_version,
                requested_freshness if requested_freshness is not None else target_version.data_freshness_seconds,
                bucket_overrides=bucket_overrides,
                check_source_access=not keeps_the_materialization,
            )
            if (
                bucket_overrides is not None
                and bucket_overrides != stored_bucket_overrides
                and target_version.saved_query is not None
            ):
                # enable only triggers an immediate Temporal run when it creates the schedule;
                # changed bucketing on an existing materialization needs an explicit refresh.
                saved_query = target_version.saved_query

                def refresh_materialization() -> None:
                    try:
                        materialize_saved_query(saved_query, trigger=MaterializationRunTrigger.ENDPOINT)
                    except Exception:
                        logger.warning(
                            "failed_to_trigger_materialization_refresh",
                            team_id=self.team.pk,
                            endpoint_name=endpoint.name,
                            saved_query_id=str(saved_query.id),
                            bucket_overrides=bucket_overrides,
                        )

                transaction.on_commit(refresh_materialization)
        except Exception as e:
            if not version_was_created or isinstance(e, PermissionDenied):
                raise
            # The new version is kept — don't fail the whole update.
            # Materialization can be retried via a subsequent update.
            logger.exception(
                "Materialization failed after version creation",
                endpoint_name=endpoint.name,
                version=target_version.version,
            )
            capture_exception(
                e,
                {
                    "product": Product.ENDPOINTS,
                    "team_id": self.team.pk,
                    "endpoint_name": endpoint.name,
                    "version": target_version.version,
                },
            )
            return str(e)
        return None

    def _log_update_activity(
        self,
        endpoint: Endpoint,
        endpoint_before_update: Endpoint,
        target_version: EndpointVersion,
        version_before_update: EndpointVersion,
        version_was_created: bool,
        previous_data_freshness_seconds: int,
        tags_change: Change | None,
    ) -> None:
        endpoint_changes = changes_between("Endpoint", previous=endpoint_before_update, current=endpoint)
        if tags_change:
            endpoint_changes.append(tags_change)
        if endpoint_changes:
            self._log_activity(
                item_id=str(endpoint.id),
                scope="Endpoint",
                activity="updated",
                detail=Detail(name=endpoint.name, changes=endpoint_changes),
            )

        if version_was_created:
            query_change = Change(
                type="EndpointVersion",
                action="changed",
                field="query",
                before=version_before_update.query,
                after=target_version.query,
            )
            self._log_activity(
                item_id=str(endpoint.id),
                scope="Endpoint",
                activity="version_created",
                detail=Detail(
                    name=endpoint.name,
                    changes=[query_change],
                    context=EndpointContext(version=target_version.version),
                ),
            )
        else:
            version_changes = [
                change
                for change in changes_between("EndpointVersion", previous=version_before_update, current=target_version)
                if change.field != "cache_ttl_seconds"
            ]
            data_freshness_seconds = target_version.data_freshness_seconds
            if data_freshness_seconds != previous_data_freshness_seconds:
                version_changes.append(
                    Change(
                        type="EndpointVersion",
                        action="changed",
                        field="data_freshness_seconds",
                        before=previous_data_freshness_seconds,
                        after=data_freshness_seconds,
                    )
                )
            if version_changes:
                self._log_activity(
                    item_id=str(endpoint.id),
                    scope="EndpointVersion",
                    activity="version_updated",
                    detail=Detail(
                        name=endpoint.name,
                        changes=version_changes,
                        context=EndpointContext(version=target_version.version),
                    ),
                )

    # ------------------------------------------------------------------
    # Destroy
    # ------------------------------------------------------------------

    def destroy(self, endpoint: Endpoint) -> None:
        """Soft-delete an endpoint and clean up materialized queries."""
        endpoint_id = str(endpoint.id)
        endpoint_name = endpoint.name

        with transaction.atomic():
            # DAG cleanup only — the saved queries themselves are reverted and soft-deleted
            # by endpoint.soft_delete() via version.disable_materialization().
            for version in endpoint.versions.filter(saved_query__isnull=False):
                try:
                    if version.saved_query:
                        self.materialization_dependencies.check_deletable(version)
                        delete_node_from_dag(version.saved_query)
                except HasDependentsError:
                    raise
                except Exception as e:
                    logger.exception(
                        "Failed to remove endpoint node from DAG on destroy",
                        endpoint_name=endpoint.name,
                        saved_query_id=version.saved_query.id if version.saved_query else None,
                    )
                    capture_exception(
                        e,
                        {
                            "product": Product.ENDPOINTS,
                            "team_id": self.team.pk,
                            "endpoint_name": endpoint.name,
                            "saved_query_id": version.saved_query.id if version and version.saved_query else None,
                        },
                    )

            endpoint.soft_delete()
        clear_endpoint_materialization_cache(
            self.team.pk, endpoint.name, versions=endpoint.versions.values_list("version", flat=True)
        )
        self._log_activity(
            item_id=endpoint_id,
            scope="Endpoint",
            activity="deleted",
            detail=Detail(name=endpoint_name),
        )
