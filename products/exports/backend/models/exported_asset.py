import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.db.models.fields.json import KeyTransform
from django.http import HttpResponse, HttpResponseRedirect
from django.utils.text import slugify
from django.utils.timezone import now

import structlog
from rest_framework.exceptions import NotFound

from posthog.exceptions_capture import capture_exception
from posthog.jwt import PosthogJwtAudience, decode_jwt, encode_jwt
from posthog.models.utils import UUIDT
from posthog.settings import DEBUG
from posthog.storage import object_storage
from posthog.storage.object_storage import ObjectStorageError
from posthog.utils import absolute_uri, validate_filters_override

from products.exports.backend.facade.exporters import DATASET_EXPORT_KIND as DATASET_EXPORT_KIND

logger = structlog.get_logger(__name__)

PUBLIC_ACCESS_TOKEN_EXP_DAYS = 365
MAX_AGE_CONTENT = 86400  # 1 day
EXPORTED_ASSET_PURPOSE_RENDER = "render"
EXPORTED_ASSET_PURPOSE_SUBSCRIPTION_DELIVERY = "subscription_delivery"

_EXPIRY_DELETE_BATCH = 1000

SEVEN_DAYS = timedelta(days=7)
THIRTY_DAYS = timedelta(days=30)
SIX_MONTHS = timedelta(days=180)


# The rasterizer interpolates this id into an internal recording API path, so anything that could
# change the shape of that path has to be rejected: separators, percent escapes, and a dot-only id,
# which is a relative segment that URL normalization collapses. Kept in step with SESSION_ID_RE in
# nodejs/src/session-replay/recording-rasterizer/capture/config.ts.
SESSION_RECORDING_ID_RE = re.compile(r"(?!\.+\Z)[A-Za-z0-9_.:-]{1,200}")


def is_valid_session_recording_id(session_recording_id: object) -> bool:
    # fullmatch, not match: `$` would also accept a trailing newline.
    return isinstance(session_recording_id, str) and bool(SESSION_RECORDING_ID_RE.fullmatch(session_recording_id))


def get_default_access_token() -> str:
    return secrets.token_urlsafe(22)


class ExportedAssetManager(models.Manager):
    def get_queryset(self):
        # keep assets whose TTL has not passed or who have no TTL set
        return super().get_queryset().filter(Q(expires_after__gte=now()) | Q(expires_after__isnull=True))


# Set by the server when the creating request's credential lacks a product read scope; never by a client.
CREDENTIAL_DENIED_SCOPES_KEY = "credential_denied_scopes"


class ExportedAsset(models.Model):
    class SourceAuthentication(models.TextChoices):
        SESSION = "session"
        PERSONAL_API_KEY = "personal_api_key", "Personal API key"
        OAUTH_ACCESS_TOKEN = "oauth_access_token", "OAuth access token"

    class ExportFormat(models.TextChoices):
        PNG = "image/png", "image/png"
        PDF = "application/pdf", "application/pdf"
        CSV = "text/csv", "text/csv"
        XLSX = (
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        WEBM = "video/webm", "video/webm"
        MP4 = "video/mp4", "video/mp4"
        GIF = "image/gif", "image/gif"
        JSON = "application/json", "application/json"
        JSONL = "application/x-ndjson", "application/x-ndjson"
        # Not in SUPPORTED_FORMATS: only system writers store it, for posters too small to justify a PNG.
        WEBP = "image/webp", "image/webp"

    SUPPORTED_FORMATS = [
        ExportFormat.PNG,
        ExportFormat.PDF,
        ExportFormat.CSV,
        ExportFormat.XLSX,
        ExportFormat.WEBM,
        ExportFormat.MP4,
        ExportFormat.GIF,
        ExportFormat.JSON,
        ExportFormat.JSONL,
    ]

    # Formats rendered by the Temporal rasterizer (headless Chromium replaying the recording) rather
    # than the browserless image/CSV path. Values are the ffmpeg output format each one renders to.
    RASTERIZED_FORMATS: dict[str, str] = {
        ExportFormat.MP4: "mp4",
        ExportFormat.WEBM: "webm",
        ExportFormat.GIF: "gif",
    }

    # Relations
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE)
    dashboard = models.ForeignKey("dashboards.Dashboard", on_delete=models.CASCADE, null=True, related_name="+")
    insight = models.ForeignKey("product_analytics.Insight", on_delete=models.CASCADE, null=True)

    # Content related fields
    export_format = models.CharField(max_length=100, choices=ExportFormat)
    content = models.BinaryField(null=True)
    created_at = models.DateTimeField(auto_now_add=True, blank=True)
    # DateTime after the created_at after which this asset should be deleted
    # ExportedAssets are *not* deleted immediately after the TTL period has passed
    # the object manager has been altered to exclude these assets
    # to allow for lazy deletes
    expires_after = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey("posthog.User", on_delete=models.SET_NULL, null=True, blank=True)
    source_authentication = models.CharField(max_length=32, choices=SourceAuthentication.choices, null=True, blank=True)
    source_credential_id = models.CharField(max_length=50, null=True, blank=True)
    # for example holds filters for CSV exports
    export_context = models.JSONField(null=True, blank=True)
    # path in object storage or some other location identifier for the asset
    # 1000 characters would hold a 20 UUID forward slash separated path with space to spare
    content_location = models.TextField(null=True, blank=True, max_length=1000)
    # If there is an exception in calculating this export, record it here to display to the user.
    exception = models.TextField(null=True, blank=True)
    # The exception class name (e.g., "QueryError", "TimeoutError") for categorization
    exception_type = models.CharField(max_length=255, null=True, blank=True)
    # Classification of the failure, see failure_handler.py for details
    failure_type = models.CharField(max_length=255, null=True, blank=True)
    # If truthy, this asset was created by an internal/system process rather than a user.
    # Excluded from the per-team user-export quota in posthog/api/exports.py.
    is_system = models.BooleanField(null=True, default=False)

    # DEPRECATED: We now use JWT for accessing assets
    access_token = models.CharField(max_length=400, null=True, blank=True, default=get_default_access_token)

    # replace the default manager with one that filters out TTL deleted objects (before their deletion is processed)
    objects = ExportedAssetManager()
    objects_including_ttl_deleted: models.Manager["ExportedAsset"] = models.Manager()

    class Meta:
        db_table = "posthog_exportedasset"
        indexes = [
            # The replay session-export get-or-create and the recording-delete cleanup both probe by
            # (team, session recording id); without this expression index they walk the team's whole asset history.
            models.Index(
                models.F("team_id"),
                KeyTransform("session_recording_id", "export_context"),
                name="exportedasset_session",
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding:
            # Deferred: the hogql database module is heavy for a model module.
            from posthog.hogql.database.database import current_credential_denied_scopes  # noqa: PLC0415

            # The export runs later in a worker with no request, so a scoped credential's table denials,
            # such as a personal API key without `tracing:read`, travel with the asset.
            if denied := current_credential_denied_scopes():
                self.export_context = {**(self.export_context or {}), CREDENTIAL_DENIED_SCOPES_KEY: sorted(denied)}
        if not self.expires_after:
            self.expires_after = self.compute_expires_after(self.export_format)

            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "expires_after"}

        super().save(*args, **kwargs)

    @classmethod
    def get_expiry_delta(cls, export_format: str) -> timedelta:
        if export_format in (cls.ExportFormat.CSV, cls.ExportFormat.XLSX, cls.ExportFormat.JSONL):
            return SEVEN_DAYS
        elif export_format in (cls.ExportFormat.MP4, cls.ExportFormat.WEBM, cls.ExportFormat.GIF):
            # Matches the bucket's `exports-video` lifecycle rule, which drops the file at 30 days.
            return THIRTY_DAYS
        return SIX_MONTHS

    @classmethod
    def compute_expires_after(cls, export_format: str) -> datetime:
        return cls.round_up_expiry(now() + cls.get_expiry_delta(export_format))

    @staticmethod
    def round_up_expiry(expiry: datetime) -> datetime:
        # Rounded up, because S3 rounds a lifecycle rule up to the next UTC midnight; rounding down
        # retires the row while the object it points at is still there.
        next_day = expiry.astimezone(UTC) + timedelta(days=1)
        return next_day.replace(hour=0, minute=0, second=0, microsecond=0)

    @property
    def has_content(self):
        return self.content is not None or self.content_location is not None

    @property
    def filename(self):
        ext = self.ExportFormat(self.export_format).name.lower()
        filename = "export"

        if self.export_context and self.export_context.get("filename"):
            filename = slugify(str(self.export_context.get("filename")))
        elif self.dashboard and self.dashboard.name is not None:
            filename = f"{filename}-{slugify(self.dashboard.name)}"
        elif self.insight:
            insight_name = self.insight.name or self.insight.derived_name or "insight"
            filename = f"{filename}-{slugify(insight_name)}"

        timestamp = self.created_at.strftime("%Y-%m-%d-%H%M%S") if self.created_at else ""
        if timestamp:
            filename = f"{filename}-{timestamp}"

        filename = f"{filename}.{ext}"

        return filename

    @property
    def file_ext(self):
        return self.export_format.split("/")[1]

    @property
    def export_type(self) -> str:
        if self.insight_id is not None:
            return "insight"
        if self.dashboard_id is not None:
            return "dashboard"
        ctx = self.export_context or {}
        if ctx.get("session_recording_id"):
            return "recording"
        if ctx.get("heatmap_url"):
            return "heatmap"
        if self.is_dataset_export:
            return DATASET_EXPORT_KIND
        return "unknown"

    def get_dashboard_filters(self) -> dict:
        saved_filters = (self.dashboard.filters if self.dashboard else None) or {}
        selected_filters = (self.export_context or {}).get("filters_override")
        if selected_filters is None:
            return saved_filters
        validate_filters_override(selected_filters)
        return {**saved_filters, **selected_filters}

    @property
    def export_kind(self) -> str | None:
        kind = (self.export_context or {}).get("kind")
        return kind if isinstance(kind, str) and kind else None

    @property
    def is_dataset_export(self) -> bool:
        return self.export_format == self.ExportFormat.JSONL and self.export_kind == DATASET_EXPORT_KIND

    @property
    def is_rasterized_export(self) -> bool:
        """Rendered by the rasterize-recording Temporal workflow, so it lives under that workflow's
        timing envelope rather than the query/screenshot timeouts the other formats inherit."""
        return self.export_format in self.RASTERIZED_FORMATS

    @property
    def is_session_recording_export(self) -> bool:
        """Teammates may retrieve by id if they can view the linked session recording."""
        return bool((self.export_context or {}).get("session_recording_id"))

    def get_analytics_metadata(self):
        return {
            "asset_id": self.id,
            "export_format": self.export_format,
            "dashboard_id": self.dashboard_id,
            "insight_id": self.insight_id,
            "export_kind": self.export_kind,
            # Scanner-driven renders (replay_vision) report through the same pipeline; without this
            # flag their volume is indistinguishable from user exports in failure-rate comparisons.
            "is_system": bool(self.is_system),
        }

    def get_public_content_url(self, expiry_delta: Optional[timedelta] = None):
        token = get_public_access_token(self, expiry_delta)
        return absolute_uri(f"/exporter/{self.filename}?token={token}")

    def get_subscription_delivery_content_url(self, expiry_delta: Optional[timedelta] = None):
        token = get_subscription_delivery_access_token(self, expiry_delta)
        return absolute_uri(f"/exporter/{self.filename}?token={token}")

    @classmethod
    def delete_expired_assets(cls):
        expired_assets = ExportedAsset.objects_including_ttl_deleted.filter(expires_after__lte=now())
        logger.info("deleting_expired_assets", count=expired_assets.count())

        # The file goes first: the row is the only pointer to it.
        stored = expired_assets.exclude(content_location=None).exclude(content_location="").order_by("id")
        # Keyset: a storage outage fails whole chunks, and an exclusion set would grow the predicate
        # by a batch on every pass.
        after_id = None
        while True:
            page = stored if after_id is None else stored.filter(id__gt=after_id)
            chunk = list(page.values_list("id", "content_location")[:_EXPIRY_DELETE_BATCH])
            if not chunk:
                break
            after_id = chunk[-1][0]
            failed = set(object_storage.delete_objects([location for _, location in chunk if location]))
            if failed:
                logger.warning("deleting_expired_assets_object_failures", count=len(failed))
            # A row whose object survived waits for the next run rather than stalling this one.
            deletable = [(asset_id, location) for asset_id, location in chunk if location not in failed]
            if deletable:
                # Matched on location as well as id: a render that finished after the snapshot has
                # already repointed the row at a new object, which this must not drop.
                ExportedAsset.objects_including_ttl_deleted.filter(
                    id__in=[asset_id for asset_id, _ in deletable],
                    content_location__in=[location for _, location in deletable],
                ).delete()

        expired_assets.filter(Q(content_location=None) | Q(content_location="")).delete()

    @classmethod
    def get_supported_format_values(cls):
        return [format_choice.value for format_choice in cls.SUPPORTED_FORMATS]


def get_public_access_token(asset: ExportedAsset, expiry_delta: Optional[timedelta] = None) -> str:
    if not expiry_delta:
        expiry_delta = timedelta(days=PUBLIC_ACCESS_TOKEN_EXP_DAYS)
    return encode_jwt(
        {"id": asset.id},
        expiry_delta=expiry_delta,
        audience=PosthogJwtAudience.EXPORTED_ASSET,
    )


def get_render_access_token(asset: ExportedAsset, expiry_delta: Optional[timedelta] = None) -> str:
    if not expiry_delta:
        expiry_delta = timedelta(minutes=15)
    return encode_jwt(
        {"id": asset.id, "purpose": EXPORTED_ASSET_PURPOSE_RENDER},
        expiry_delta=expiry_delta,
        audience=PosthogJwtAudience.EXPORTED_ASSET,
    )


def get_subscription_delivery_access_token(asset: ExportedAsset, expiry_delta: Optional[timedelta] = None) -> str:
    if not expiry_delta:
        expiry_delta = timedelta(days=PUBLIC_ACCESS_TOKEN_EXP_DAYS)
    return encode_jwt(
        {"id": asset.id, "purpose": EXPORTED_ASSET_PURPOSE_SUBSCRIPTION_DELIVERY},
        expiry_delta=expiry_delta,
        audience=PosthogJwtAudience.EXPORTED_ASSET,
    )


def asset_for_token(token: str) -> tuple[ExportedAsset, str | None]:
    info = decode_jwt(token, audience=PosthogJwtAudience.EXPORTED_ASSET)
    asset = ExportedAsset.objects.select_related("dashboard", "insight", "team__organization").get(pk=info["id"])
    return asset, info.get("purpose")


# Formats direct mode may buffer through a web worker. Rendered chart/dashboard screenshots
# are size-bounded; videos and spreadsheets are not, and read_bytes loads the whole object,
# so unbounded formats keep the presigned redirect regardless of ?direct.
_DIRECT_CONTENT_FORMATS = frozenset({ExportedAsset.ExportFormat.PNG})


def get_content_response(asset: ExportedAsset, download: bool = False, direct: bool = False):
    # direct=True serves the bytes instead of redirecting to a presigned object-storage URL,
    # for API clients (e.g. sandboxed agents) that can reach PostHog but not the storage host.
    direct = direct and asset.export_format in _DIRECT_CONTENT_FORMATS
    if asset.content_location and not direct:
        content_disposition = f'attachment; filename="{asset.filename}"' if download else None
        presigned_url = object_storage.get_presigned_url(
            asset.content_location,
            content_type=asset.export_format,
            content_disposition=content_disposition,
        )
        # Local dev presigns against the localhost object-storage container, which external
        # fetchers (e.g. Slack's image proxy through a tunnel) can't reach — serve bytes instead.
        if presigned_url and not (DEBUG and urlparse(presigned_url).hostname in ("localhost", "127.0.0.1")):
            return HttpResponseRedirect(presigned_url)

    content = asset.content
    if content is None and asset.content_location:
        content = object_storage.read_bytes(asset.content_location)
    if content is None:
        raise NotFound()

    res = HttpResponse(content, content_type=asset.export_format)
    if download:
        res["Content-Disposition"] = f'attachment; filename="{asset.filename}"'

    if not DEBUG:
        res["Cache-Control"] = f"max-age={MAX_AGE_CONTENT}"

    return res


def save_content(exported_asset: ExportedAsset, content: bytes) -> None:
    try:
        if settings.OBJECT_STORAGE_ENABLED:
            save_content_to_object_storage(exported_asset, content)
        else:
            save_content_to_exported_asset(exported_asset, content)
    except ObjectStorageError as ose:
        capture_exception(ose)
        logger.error(
            "exported_asset.object-storage-error",
            exported_asset_id=exported_asset.id,
            exception=ose,
            exc_info=True,
        )
        save_content_to_exported_asset(exported_asset, content)


def save_content_to_exported_asset(exported_asset: ExportedAsset, content: bytes) -> None:
    exported_asset.content = content
    exported_asset.save(update_fields=["content"])


def save_content_to_object_storage(exported_asset: ExportedAsset, content: bytes) -> None:
    object_path = _get_object_path(exported_asset)
    object_storage.write(object_path, content)
    exported_asset.content_location = object_path
    exported_asset.save(update_fields=["content_location"])


def _get_object_path(exported_asset: ExportedAsset) -> str:
    path_parts: list[str] = [
        settings.OBJECT_STORAGE_EXPORTS_FOLDER,
        exported_asset.export_format.split("/")[1],
        f"team-{exported_asset.team.id}",
        f"task-{exported_asset.id}",
        str(UUIDT()),
    ]
    return "/".join(path_parts)


def save_content_from_file(
    exported_asset: ExportedAsset,
    file_path: str,
    *,
    max_database_bytes: int | None = None,
) -> None:
    storage_error: ObjectStorageError | None = None
    try:
        if settings.OBJECT_STORAGE_ENABLED:
            object_path = _get_object_path(exported_asset)
            object_storage.write_from_file(object_path, file_path)
            exported_asset.content_location = object_path
            exported_asset.save(update_fields=["content_location"])
            return
    except ObjectStorageError as error:
        storage_error = error
        capture_exception(error)
        logger.error(
            "exported_asset.object-storage-error",
            exported_asset_id=exported_asset.id,
            exception=error,
            exc_info=True,
        )
    if max_database_bytes is not None and Path(file_path).stat().st_size > max_database_bytes:
        if storage_error is not None:
            raise storage_error
        raise ValueError("The export is too large to store without object storage.")
    with open(file_path, "rb") as f:
        save_content_to_exported_asset(exported_asset, f.read())
