import secrets
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from posthog.models.share_password import SharePassword

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

import structlog

from posthog.jwt import PosthogJwtAudience, encode_jwt

from products.product_analytics.backend.facade.models import Insight

logger = structlog.get_logger(__name__)


def get_default_access_token() -> str:
    return secrets.token_urlsafe(22)


SHARED_INSIGHT_IDS_CONTEXT_KEY = "shared_insight_ids"


def withheld_shared_insight(context: dict[str, Any], insight: Insight) -> dict[str, Any] | None:
    """The redacted form of an insight that the share may not show, or None if it may show it."""
    shared_insight_ids = context.get(SHARED_INSIGHT_IDS_CONTEXT_KEY)
    if shared_insight_ids is None or insight.id in shared_insight_ids:
        return None
    return {"id": insight.id, "short_id": insight.short_id, "user_access_level": "none"}


class SharingConfiguration(models.Model):
    # Relations
    team = models.ForeignKey("Team", on_delete=models.CASCADE)
    dashboard = models.ForeignKey("dashboards.Dashboard", on_delete=models.CASCADE, null=True)
    insight = models.ForeignKey("product_analytics.Insight", on_delete=models.CASCADE, null=True)
    recording = models.ForeignKey(
        "replay.SessionRecording",
        related_name="sharing_configurations",
        on_delete=models.CASCADE,
        to_field="session_id",
        null=True,
        blank=True,
    )
    notebook = models.ForeignKey(
        "notebooks.Notebook",
        related_name="sharing_configurations",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    interviewee_context = models.ForeignKey(
        "user_interviews.IntervieweeContext",
        related_name="sharing_configurations",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )

    shared_by = models.ForeignKey(
        "posthog.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        db_constraint=False,
        db_index=False,
    )

    created_at = models.DateTimeField(auto_now_add=True, blank=True)

    enabled = models.BooleanField(default=False)
    access_token = models.CharField(
        max_length=400,
        null=True,
        blank=True,
        default=get_default_access_token,
        unique=True,
    )

    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="When this sharing configuration expires (null = active)"
    )

    settings = models.JSONField(null=True, blank=True, help_text="JSON settings for storing configuration options")

    password_required = models.BooleanField(default=False)

    class Meta:
        indexes = [models.Index(fields=["shared_by"], name="sharingconfig_shared_by_idx")]

    @classmethod
    def shareable_resource_fields(cls) -> frozenset[str]:
        """The FK fields that point at a shareable resource - every relation except the team tenant FK.

        The sharing API cross-checks this against its per-resource edit-permission registry at import
        time, so a newly added shareable resource cannot ship without an explicit access-control decision.
        """
        return frozenset(
            field.name
            for field in cls._meta.fields
            if field.is_relation and field.many_to_one and field.name not in {"team", "shared_by"}
        )

    @classmethod
    def _resource_lookup(
        cls,
        *,
        team_id: int,
        dashboard: models.Model | None = None,
        insight: models.Model | None = None,
        recording: models.Model | None = None,
        notebook: models.Model | None = None,
        interviewee_context: models.Model | None = None,
    ) -> dict[str, Any]:
        return {
            "team_id": team_id,
            "dashboard": dashboard,
            "insight": insight,
            "recording": recording,
            "notebook": notebook,
            "interviewee_context": interviewee_context,
        }

    @classmethod
    def tokens_active_q(cls) -> models.Q:
        """Matches shares whose public tokens currently work: enabled, and either unexpired or
        inside the rotation grace period. This is the exposure question ("does a working link
        exist?") - distinct from queryset_active_for_resource, which picks the current config row
        for a resource and ignores grace-period duplicates."""
        return models.Q(enabled=True) & (models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now()))

    @classmethod
    def without_retired_resources_q(cls, prefix: str = "") -> models.Q:
        """Excludes configs that share a resource of a retired product, so their tokens authenticate
        nothing and resolve like an unknown token. Every access token lookup must apply it. Pass
        ``prefix`` (for example ``"sharing_configuration__"``) when filtering a related model."""
        return models.Q(**{f"{prefix}interviewee_context__isnull": True})

    @classmethod
    def queryset_active_for_resource(cls, **resource_lookup: Any) -> models.QuerySet["SharingConfiguration"]:
        return cls.objects.filter(**resource_lookup, expires_at__isnull=True).order_by("-created_at")

    @classmethod
    def expire_duplicate_active_configs(
        cls,
        *,
        keep: "SharingConfiguration",
        duplicate_pks: list[int] | None = None,
        **resource_lookup: Any,
    ) -> int:
        duplicate_ids = duplicate_pks
        if duplicate_ids is None:
            duplicate_ids = list(
                cls.queryset_active_for_resource(**resource_lookup).exclude(pk=keep.pk).values_list("pk", flat=True)
            )
        if not duplicate_ids:
            return 0

        updated = cls.objects.filter(pk__in=duplicate_ids).update(expires_at=timezone.now())
        logger.warning(
            "sharing_configuration_duplicates_expired",
            kept_config_id=keep.pk,
            expired_config_ids=duplicate_ids,
            team_id=resource_lookup.get("team_id"),
        )
        return updated

    @classmethod
    def get_active_for_resource(cls, *, dedupe: bool = False, **resource_lookup: Any) -> "SharingConfiguration | None":
        if not dedupe:
            return cls.queryset_active_for_resource(**resource_lookup).first()

        with transaction.atomic():
            active_configs = list(cls.queryset_active_for_resource(**resource_lookup).select_for_update())
            if not active_configs:
                return None

            keep = active_configs[0]
            duplicate_pks = [config.pk for config in active_configs[1:]]
            if duplicate_pks:
                cls.expire_duplicate_active_configs(keep=keep, duplicate_pks=duplicate_pks, **resource_lookup)

            return keep

    def lock_resource(self) -> None:
        # Resolve each parent model from its own FK instead of importing it. This keeps the module
        # free of product imports.
        for field_name in ("dashboard", "insight", "notebook", "recording", "interviewee_context"):
            fk_value = getattr(self, f"{field_name}_id")
            if not fk_value:
                continue

            field = cast("models.ForeignKey", self._meta.get_field(field_name))
            related_model = cast("type[models.Model]", field.related_model)
            target_field_name = field.target_field.name
            related_model._default_manager.select_for_update().get(
                **{target_field_name: fk_value, "team_id": self.team_id}
            )
            return

    def _resource_lookup_for_instance(self) -> dict[str, Any]:
        return self._resource_lookup(
            team_id=self.team_id,
            dashboard=self.dashboard,
            insight=self.insight,
            recording=self.recording,
            notebook=self.notebook,
            interviewee_context=self.interviewee_context,
        )

    def rotate_access_token(self) -> "SharingConfiguration":
        """Create a new sharing configuration and expire the current one"""
        resource_lookup = self._resource_lookup_for_instance()

        with transaction.atomic():
            self.lock_resource()

            active_configs = list(
                SharingConfiguration.objects.select_for_update()
                .filter(**resource_lookup, expires_at__isnull=True)
                .order_by("-created_at")
            )

            if not active_configs:
                source = self
            else:
                source = active_configs[0]
                expire_at = timezone.now() + timedelta(seconds=settings.SHARING_TOKEN_GRACE_PERIOD_SECONDS)
                SharingConfiguration.objects.filter(pk__in=[config.pk for config in active_configs]).update(
                    expires_at=expire_at
                )

                if len(active_configs) > 1:
                    logger.warning(
                        "sharing_configuration_duplicates_expired_during_rotation",
                        kept_config_id=source.pk,
                        expired_config_ids=[config.pk for config in active_configs[1:]],
                        team_id=self.team_id,
                    )

            new_config = SharingConfiguration.objects.create(
                team=source.team,
                dashboard=source.dashboard,
                insight=source.insight,
                recording=source.recording,
                notebook=source.notebook,
                interviewee_context=source.interviewee_context,
                enabled=source.enabled,
                shared_by_id=source.shared_by_id,
                settings=source.settings,
                password_required=source.password_required,
            )

            if source.password_required:
                from posthog.models.share_password import SharePassword

                for pw in source.share_passwords.filter(is_active=True):
                    SharePassword.objects.create(
                        sharing_configuration=new_config,
                        password_hash=pw.password_hash,
                        created_by=pw.created_by,
                        note=pw.note,
                        is_active=True,
                    )

        logger.info(
            "sharing_token_rotated",
            old_config_id=source.pk,
            new_config_id=new_config.pk,
            team_id=self.team_id,
        )

        return new_config

    def generate_password_protected_token(self, share_password: "SharePassword") -> str:
        """
        Generate a JWT token for password-protected sharing access.
        This token is time-limited and scoped to the specific SharePassword used for authentication.
        """
        if not self.password_required:
            raise ValueError("Cannot generate password-protected token for non-password-protected sharing")

        return encode_jwt(
            payload={
                "share_password_id": share_password.id,
                "team_id": self.team_id,
                "access_token": self.access_token,  # Include for validation
            },
            expiry_delta=timedelta(hours=24),  # 24-hour session duration
            audience=PosthogJwtAudience.SHARING_PASSWORD_PROTECTED,
        )

    def can_access_object(self, obj: models.Model):
        if obj.team_id != self.team_id:  # type: ignore
            return False

        if obj._meta.object_name == "Insight" and (self.dashboard or self.notebook):
            return cast(Insight, obj).id in self.get_connected_insight_ids()

        for comparison in [self.insight, self.dashboard, self.recording, self.notebook, self.interviewee_context]:
            if comparison and comparison == obj:
                return True

        return False

    def get_connected_insight_ids(self) -> list[int]:
        """The insights this share serves: for a dashboard or notebook, only the ones the publisher can view now.

        Enabling a share checks access to the shared resource only, which for a shared insight is the insight itself.
        """
        insight_ids = self.get_referenced_insight_ids()
        if self.insight or not insight_ids:
            return insight_ids
        return self._insight_ids_visible_to_publisher(insight_ids)

    def _insight_ids_visible_to_publisher(self, insight_ids: list[int]) -> list[int]:
        from posthog.models.organization import OrganizationMembership

        from products.access_control.backend.facade.api import object_ids_restricted_from_any_member
        from products.access_control.backend.facade.user_access_control import (
            UserAccessControl,
            access_level_satisfied_for_resource,
        )

        insights = list(Insight.objects.filter(id__in=insight_ids).values_list("id", "team_id", "created_by_id"))
        team_ids = {team_id for _, team_id, _ in insights}

        publisher_is_member = (
            self.shared_by_id is not None
            and OrganizationMembership.objects.filter(
                organization_id=self.team.organization_id, user_id=self.shared_by_id, user__is_active=True
            ).exists()
        )
        if not publisher_is_member:
            # Shares enabled before shared_by was recorded have no publisher, and a publisher who
            # left the organization has no access to resolve. Hide every insight that a rule
            # restricts from any member, because nobody can say who was meant to see it.
            restricted = {
                (team_id, insight_id)
                for team_id in team_ids
                for insight_id in object_ids_restricted_from_any_member(
                    team_id=team_id, resource="insight", required_level="viewer"
                )
            }
            return [insight_id for insight_id, team_id, _ in insights if (team_id, str(insight_id)) not in restricted]

        assert self.shared_by is not None
        # A tile insight can belong to a sibling environment, whose own rules decide its access.
        access_by_team = UserAccessControl(self.shared_by, team=self.team).for_team_ids(team_ids)
        visible: list[int] = []
        for team_id, access_control in access_by_team.items():
            levels = access_control.bulk_object_access_levels(
                "insight",
                [(str(insight_id), created_by_id) for insight_id, tid, created_by_id in insights if tid == team_id],
            )
            visible.extend(
                int(insight_id)
                for insight_id, level in levels.items()
                if level and access_level_satisfied_for_resource("insight", level, "viewer")
            )
        return visible

    def get_referenced_insight_ids(self) -> list[int]:
        if self.insight:
            if self.insight.deleted:
                return []
            return [self.insight.id]
        elif self.dashboard:
            if self.dashboard.deleted:
                return []
            # Check whether this sharing configuration's dashboard contains this insight
            return list(self.dashboard.tiles.exclude(insight__deleted=True).values_list("insight__id", flat=True))
        elif self.notebook:
            # Recompute on every call so that edits to the notebook automatically grant/revoke access
            # to the insights it embeds. Mirrors dashboard semantics.
            from products.notebooks.backend.facade.content import extract_referenced_insight_short_ids

            if self.notebook.deleted:
                return []
            short_ids = extract_referenced_insight_short_ids(self.notebook.content)
            if not short_ids:
                return []
            return list(
                Insight.objects.filter(
                    team=self.team,
                    short_id__in=short_ids,
                    deleted=False,
                ).values_list("id", flat=True)
            )
        return []
