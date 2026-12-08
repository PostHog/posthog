import os
import time
import errno
import signal
import datetime
import selectors
import subprocess
from dataclasses import dataclass
from enum import StrEnum
from typing import IO, Any, Literal, Optional, cast
from uuid import UUID

from django.conf import settings
from django.core import exceptions
from django.db import models, transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch.dispatcher import receiver

from rest_framework.exceptions import ValidationError
from semantic_version.base import SimpleSpec

from posthog.cloud_utils import is_cloud
from posthog.constants import FROZEN_POSTHOG_VERSION
from posthog.dataclasses import frozen
from posthog.enums import LabeledStrEnum
from posthog.models.organization import Organization
from posthog.models.signals import mutable_receiver
from posthog.models.team import Team
from posthog.models.utils import UUIDTModel, sane_repr
from posthog.plugins.access import can_install_plugins
from posthog.plugins.plugin_server_api import populate_plugin_capabilities_on_workers, reload_plugins_on_workers
from posthog.plugins.site import get_decide_site_apps, get_decide_site_functions
from posthog.plugins.utils import (
    download_plugin_archive,
    extract_plugin_code,
    get_file_from_archive,
    load_json_file,
    parse_url,
)

try:
    from posthog.clickhouse.client import sync_execute
except ImportError:
    pass


def raise_if_plugin_installed(url: str):
    url_without_private_key = url.split("?")[0]
    if Plugin.objects.filter(
        models.Q(url=url_without_private_key) | models.Q(url__startswith=f"{url_without_private_key}?")
    ).exists():
        raise ValidationError(f'Plugin from URL "{url_without_private_key}" already installed!')


def update_validated_data_from_url(validated_data: dict[str, Any], url: str) -> dict[str, Any]:
    """If remote plugin, download the archive and get up-to-date validated_data from there. Returns plugin.json."""
    plugin_json: Optional[dict[str, Any]]
    if url.startswith("file:"):
        # A local plugin reads its plugin.json from the app server's filesystem, and the caller chooses the path.
        # Only local development installs plugins this way, so refuse the scheme everywhere else.
        if not settings.DEBUG:
            raise ValidationError("Must be a GitHub/GitLab repository or a npm package URL!")
        plugin_path = url[5:]
        plugin_json_path = os.path.join(plugin_path, "plugin.json")
        plugin_json = cast(Optional[dict[str, Any]], load_json_file(plugin_json_path))
        if not plugin_json:
            raise ValidationError(f"Could not load plugin.json from: {plugin_json_path}")
        validated_data["plugin_type"] = "local"
        validated_data["url"] = url
        validated_data["tag"] = None
        validated_data["latest_tag"] = None
        validated_data["archive"] = None
        validated_data["name"] = plugin_json.get("name", plugin_json_path.split("/")[-2])
        validated_data["icon"] = plugin_json.get("icon", None)
        validated_data["description"] = plugin_json.get("description", "")
        validated_data["config_schema"] = plugin_json.get("config", [])
        validated_data["public_jobs"] = plugin_json.get("publicJobs", {})
        posthog_version = plugin_json.get("posthogVersion", None)
        validated_data["is_stateless"] = plugin_json.get("stateless", False)
    else:
        parsed_url = parse_url(url, get_latest_if_none=True)
        if parsed_url:
            validated_data["url"] = url
            validated_data["tag"] = parsed_url.get("tag", None)
            validated_data["latest_tag"] = parsed_url.get("tag", None)
            validated_data["archive"] = download_plugin_archive(validated_data["url"], validated_data["tag"])
            plugin_json = cast(
                Optional[dict[str, Any]],
                get_file_from_archive(validated_data["archive"], "plugin.json"),
            )
            if not plugin_json:
                raise ValidationError("Could not find plugin.json in the plugin")
            validated_data["name"] = plugin_json["name"]
            validated_data["description"] = plugin_json.get("description", "")
            validated_data["icon"] = plugin_json.get("icon", None)
            validated_data["config_schema"] = plugin_json.get("config", [])
            validated_data["public_jobs"] = plugin_json.get("publicJobs", {})
            posthog_version = plugin_json.get("posthogVersion", None)
            validated_data["is_stateless"] = plugin_json.get("stateless", False)

            if validated_data["is_stateless"] and len(validated_data["config_schema"]) > 0:
                raise ValidationError("Stateless plugins cannot have a config!")
        else:
            raise ValidationError("Must be a GitHub/GitLab repository or a npm package URL!")

        # Keep plugin type as "repository" or reset to "custom" if it was something else.
        if (
            validated_data.get("plugin_type", None) != Plugin.PluginType.CUSTOM
            and validated_data.get("plugin_type", None) != Plugin.PluginType.REPOSITORY
        ):
            validated_data["plugin_type"] = Plugin.PluginType.CUSTOM

    if posthog_version and not is_cloud():
        # Legacy: PostHog is no longer versioned
        try:
            spec = SimpleSpec(posthog_version.replace(" ", ""))
        except ValueError:
            raise ValidationError(f'Invalid PostHog semantic version requirement "{posthog_version}"!')
        if FROZEN_POSTHOG_VERSION not in spec:
            raise ValidationError(
                f'Currently running PostHog version {FROZEN_POSTHOG_VERSION} does not match this plugin\'s semantic version requirement "{posthog_version}".'
            )

    return plugin_json


def get_secret_fields(config_schema: dict[str, Any] | list[dict[str, Any]]) -> set[str]:
    if isinstance(config_schema, dict):
        return {key for key, field in config_schema.items() if isinstance(field, dict) and field.get("secret")}
    return {field["key"] for field in config_schema if isinstance(field, dict) and field.get("secret")}


class PluginManager(models.Manager):
    def install(self, **kwargs) -> "Plugin":
        if "organization_id" not in kwargs and "organization" in kwargs:
            kwargs["organization_id"] = kwargs["organization"].id
        plugin_json: Optional[dict[str, Any]] = None
        if kwargs.get("plugin_type", None) != Plugin.PluginType.SOURCE:
            plugin_json = update_validated_data_from_url(kwargs, kwargs["url"])
            raise_if_plugin_installed(kwargs["url"])
        with transaction.atomic():
            plugin = Plugin.objects.create(**kwargs)
            if plugin_json:
                PluginSourceFile.objects.sync_from_plugin_archive(plugin, plugin_json)

        populate_plugin_capabilities_on_workers(plugin.id)
        return plugin


class Plugin(models.Model):
    class PluginType(models.TextChoices):
        LOCAL = "local", "local"  # url starts with "file:"
        CUSTOM = (
            "custom",
            "custom",
        )  # github or npm url downloaded as zip or tar.gz into field "archive"
        REPOSITORY = (
            "repository",
            "repository",
        )  # same, but originating from our plugins.json repository
        SOURCE = (
            "source",
            "source",
        )  # coded inside the browser (versioned via plugin_source_version)
        INLINE = (
            "inline",
            "inline",
        )  # Code checked into plugin_server, url starts with "inline:"

    # DEPRECATED: plugin-server will own all plugin code, org relations don't make sense
    organization = models.ForeignKey(
        "posthog.Organization",
        on_delete=models.CASCADE,
        related_name="plugins",
        related_query_name="plugin",
        null=True,
    )
    plugin_type = models.CharField(max_length=200, null=True, blank=True, choices=PluginType, default=None)
    is_global = models.BooleanField(default=False)  # Whether plugin is installed for all orgs
    is_preinstalled = models.BooleanField(default=False)
    is_stateless = models.BooleanField(
        default=False, null=True, blank=True
    )  # Whether plugin can run one VM across teams

    name = models.CharField(max_length=200, null=True, blank=True)
    description = models.TextField(null=True, blank=True)
    url = models.CharField(max_length=800, null=True, blank=True, unique=True)
    icon = models.CharField(max_length=800, null=True, blank=True)
    # Describe the fields to ask in the interface; store answers in PluginConfig->config
    # - config_schema = { [fieldKey]: { name: 'api key', type: 'string', default: '', required: true }  }
    config_schema = models.JSONField(default=dict, blank=True)
    tag = models.CharField(max_length=200, null=True, blank=True)
    archive = models.BinaryField(blank=True, null=True)
    latest_tag = models.CharField(max_length=800, null=True, blank=True)
    latest_tag_checked_at = models.DateTimeField(null=True, blank=True)
    capabilities = models.JSONField(default=dict)
    metrics = models.JSONField(default=dict, null=True, blank=True)
    public_jobs = models.JSONField(default=dict, null=True, blank=True)

    # DEPRECATED: not used for anything, all install and config errors are in PluginConfig.error
    error = models.JSONField(default=None, null=True, blank=True)
    # DEPRECATED: this was used when syncing posthog.json with the db on app start
    from_json = models.BooleanField(default=False)
    # DEPRECATED: this was used when syncing posthog.json with the db on app start
    from_web = models.BooleanField(default=False)
    # DEPRECATED: using PluginSourceFile model instead
    source = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(null=True, blank=True)
    log_level = models.IntegerField(null=True, blank=True)

    # Some plugins are private, only certain organizations should be able to access them
    # Sometimes we want to deprecate plugins, where the first step is limiting access to organizations using them
    # Sometimes we want to test out new plugins by only enabling them for certain organizations at first
    has_private_access = models.ManyToManyField(Organization)

    objects: PluginManager = PluginManager()

    class Meta:
        db_table = "posthog_plugin"

    __repr__ = sane_repr("id", "name", "organization_id", "is_global")

    def __str__(self) -> str:
        if not self.name:
            return f"ID {self.id}"
        return self.name

    def get_default_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {}
        config_schema = self.config_schema
        if isinstance(config_schema, dict):
            for key, config_entry in config_schema.items():
                default = config_entry.get("default")
                if default is not None:
                    config[key] = default
        elif isinstance(config_schema, list):
            for config_entry in config_schema:
                default = config_entry.get("default")
                if default is not None:
                    config[config_entry["key"]] = default
        return config


class PluginConfig(models.Model):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True)
    plugin = models.ForeignKey("cdp.Plugin", on_delete=models.CASCADE)
    enabled = models.BooleanField(default=False)
    order = models.IntegerField()
    config = models.JSONField(default=dict)
    # DEPRECATED: use `plugin_log_entries` or `app_metrics` in ClickHouse instead
    # Error when running this plugin on an event (frontend: PluginErrorType)
    # - e.g: "undefined is not a function on index.js line 23"
    # - error = { message: "Exception in processEvent()", time: "iso-string", ...meta }
    error = models.JSONField(default=None, null=True, blank=True)
    # Used to access site.ts from a public URL
    web_token = models.CharField(max_length=64, default=None, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Used in the frontend
    name = models.CharField(max_length=400, null=True, blank=True)
    description = models.CharField(max_length=1000, null=True, blank=True)
    # Used in the frontend to hide pluginConfigs that user deleted
    deleted = models.BooleanField(default=False, null=True)

    # If set we will filter the plugin triggers for this event
    filters = models.JSONField(null=True, blank=True)

    # DEPRECATED - this never actually got used - filters is the way to go
    match_action = models.ForeignKey(
        "actions.Action",
        on_delete=models.SET_NULL,
        related_name="plugin_configs",
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "posthog_pluginconfig"
        indexes = [
            models.Index(fields=["web_token"]),
            models.Index(fields=["enabled"]),
        ]


class PluginAttachment(models.Model):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, null=True)
    plugin_config = models.ForeignKey("cdp.PluginConfig", on_delete=models.CASCADE, null=True)
    key = models.CharField(max_length=200)
    content_type = models.CharField(max_length=200)
    file_name = models.CharField(max_length=200)
    file_size = models.IntegerField()
    contents = models.BinaryField()

    class Meta:
        db_table = "posthog_pluginattachment"

    def parse_contents(self) -> str | None:
        contents: bytes | None = bytes(self.contents) if self.contents else None
        if not contents:
            return None

        try:
            if self.content_type == "application/json" or self.content_type == "text/plain":
                return contents.decode("utf-8")
            return None
        except Exception:
            return None


class PluginStorage(models.Model):
    plugin_config = models.ForeignKey("cdp.PluginConfig", on_delete=models.CASCADE)
    key = models.CharField(max_length=200)
    value = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "posthog_pluginstorage"
        constraints = [
            models.UniqueConstraint(
                fields=["plugin_config_id", "key"],
                name="posthog_unique_plugin_storage_key",
            )
        ]


class PluginLogEntrySource(StrEnum):
    SYSTEM = "SYSTEM"
    PLUGIN = "PLUGIN"
    CONSOLE = "CONSOLE"


class PluginLogEntryType(LabeledStrEnum):
    DEBUG = "DEBUG"
    LOG = "LOG"
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"


TRANSPILE_TIMEOUT_SECONDS = 15.0
TRANSPILE_MAX_INPUT_BYTES = 1_000_000
TRANSPILE_MAX_OUTPUT_BYTES = 5_000_000
TRANSPILE_MAX_OLD_SPACE_MB = 256
TRANSPILE_READ_CHUNK_BYTES = 65_536


class TranspilerError(Exception):
    pass


class TranspilerResourceError(TranspilerError):
    def __init__(self, message: str, *, is_size_limit: bool = False) -> None:
        super().__init__(message)
        self.is_size_limit = is_size_limit


def _is_resource_limit_exit(returncode: int, stderr_text: str) -> bool:
    if returncode in (-signal.SIGABRT, -signal.SIGKILL, 134, 137):
        return True
    lowered = stderr_text.lower()
    return "heap out of memory" in lowered or "allocation failed" in lowered


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


@dataclass(frozen=True)
class _TranspilerResult:
    returncode: int
    stdout: bytes
    stderr: bytes


def _close_stream_quietly(stream: IO[bytes] | None) -> None:
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


def _unregister_and_close(selector: selectors.BaseSelector, stream: IO[bytes]) -> None:
    selector.unregister(stream)
    _close_stream_quietly(stream)


def _write_stdin_chunk(
    selector: selectors.BaseSelector,
    stream: IO[bytes],
    fd: int,
    stdin_view: memoryview,
    stdin_offset: int,
) -> int:
    try:
        written = os.write(fd, stdin_view[stdin_offset : stdin_offset + TRANSPILE_READ_CHUNK_BYTES])
    except BlockingIOError:
        return stdin_offset
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return stdin_offset
        _unregister_and_close(selector, stream)
        return len(stdin_view)
    new_offset = stdin_offset + written
    if new_offset >= len(stdin_view):
        _unregister_and_close(selector, stream)
    return new_offset


def _read_output_chunk(
    selector: selectors.BaseSelector,
    stream: IO[bytes],
    fd: int,
    label: str,
    target: bytearray,
    max_output_bytes: int,
) -> None:
    try:
        chunk = os.read(fd, TRANSPILE_READ_CHUNK_BYTES)
    except BlockingIOError:
        return
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
            return
        chunk = b""
    if not chunk:
        _unregister_and_close(selector, stream)
        return
    target.extend(chunk)
    if len(target) > max_output_bytes:
        raise TranspilerResourceError(f"Transpiler {label} output exceeds maximum allowed size", is_size_limit=True)


def _remaining_seconds(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TranspilerResourceError("Transpiler timed out")
    return remaining


def _wait_for_exit_without_reaping(process: subprocess.Popen[bytes], deadline: float) -> None:
    while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
        time.sleep(min(0.01, _remaining_seconds(deadline)))


def _kill_process_group_quietly(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


def _reap_exited_process_group(process: subprocess.Popen[bytes], deadline: float) -> int:
    if not hasattr(os, "waitid"):
        try:
            returncode = process.wait(timeout=_remaining_seconds(deadline))
        except subprocess.TimeoutExpired as exc:
            raise TranspilerResourceError("Transpiler timed out") from exc
        _kill_process_group_quietly(process.pid)
        return returncode
    _wait_for_exit_without_reaping(process, deadline)
    _kill_process_group_quietly(process.pid)
    return process.wait()


def _run_bounded_transpiler(
    args: list[str],
    input_bytes: bytes,
    timeout_seconds: float,
    max_output_bytes: int,
) -> _TranspilerResult:
    process = subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    selector: Optional[selectors.BaseSelector] = None
    reaped = False
    try:
        selector = selectors.DefaultSelector()
        stdout_buf = bytearray()
        stderr_buf = bytearray()
        stdin_view = memoryview(input_bytes)
        stdin_offset = 0
        deadline = time.monotonic() + timeout_seconds

        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        for stream in (process.stdin, process.stdout, process.stderr):
            os.set_blocking(stream.fileno(), False)

        if input_bytes:
            selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
        else:
            _close_stream_quietly(process.stdin)
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")

        while selector.get_map():
            events = selector.select(timeout=_remaining_seconds(deadline))
            if not events:
                raise TranspilerResourceError("Transpiler timed out")
            for key, _ in events:
                file_stream = cast(IO[bytes], key.fileobj)
                if key.data == "stdin":
                    stdin_offset = _write_stdin_chunk(selector, file_stream, key.fd, stdin_view, stdin_offset)
                else:
                    target = stdout_buf if key.data == "stdout" else stderr_buf
                    _read_output_chunk(selector, file_stream, key.fd, key.data, target, max_output_bytes)

        returncode = _reap_exited_process_group(process, deadline)
        reaped = True
        return _TranspilerResult(returncode=returncode, stdout=bytes(stdout_buf), stderr=bytes(stderr_buf))
    finally:
        if selector is not None:
            selector.close()
        _close_stream_quietly(process.stdin)
        _close_stream_quietly(process.stdout)
        _close_stream_quietly(process.stderr)
        if not reaped:
            _terminate_process_group(process)


def transpile(
    input_string: str,
    type: Literal["site", "frontend"] = "site",
    *,
    timeout_seconds: Optional[float] = None,
    max_input_bytes: Optional[int] = None,
    max_output_bytes: Optional[int] = None,
) -> Optional[str]:
    from posthog.settings.base_variables import BASE_DIR

    resolved_timeout = TRANSPILE_TIMEOUT_SECONDS if timeout_seconds is None else timeout_seconds
    resolved_max_input = TRANSPILE_MAX_INPUT_BYTES if max_input_bytes is None else max_input_bytes
    resolved_max_output = TRANSPILE_MAX_OUTPUT_BYTES if max_output_bytes is None else max_output_bytes

    transpiler_path = os.path.join(BASE_DIR, "common/plugin_transpiler/dist/index.js")
    if type not in ["site", "frontend"]:
        raise Exception('Invalid type. Must be "site" or "frontend".')

    if len(input_string) > resolved_max_input:
        raise TranspilerResourceError(
            f"Transpiler input exceeds maximum allowed size ({resolved_max_input} bytes)", is_size_limit=True
        )

    input_bytes = input_string.encode("utf-8")
    if len(input_bytes) > resolved_max_input:
        raise TranspilerResourceError(
            f"Transpiler input exceeds maximum allowed size ({resolved_max_input} bytes)", is_size_limit=True
        )

    result = _run_bounded_transpiler(
        ["node", f"--max-old-space-size={TRANSPILE_MAX_OLD_SPACE_MB}", transpiler_path, "--type", type],
        input_bytes=input_bytes,
        timeout_seconds=resolved_timeout,
        max_output_bytes=resolved_max_output,
    )
    if result.returncode != 0:
        stderr_text = result.stderr.decode("utf-8", errors="replace")
        if _is_resource_limit_exit(result.returncode, stderr_text):
            raise TranspilerResourceError(stderr_text)
        raise TranspilerError(stderr_text)
    return result.stdout.decode("utf-8")


class PluginSourceFileManager(models.Manager):
    def sync_from_plugin_archive(
        self, plugin: Plugin, plugin_json_parsed: Optional[dict[str, Any]] = None
    ) -> tuple[
        "PluginSourceFile",
        Optional["PluginSourceFile"],
        Optional["PluginSourceFile"],
        Optional["PluginSourceFile"],
    ]:
        """Create PluginSourceFile objects from a plugin that has an archive.

        If plugin.json has already been parsed before this is called, its value can be passed in as an optimization."""
        try:
            archive = bytes(plugin.archive) if plugin.archive else None
            code = extract_plugin_code(archive, plugin_json_parsed)
        except ValueError as e:
            raise exceptions.ValidationError(f"{e} in plugin {plugin}")

        # If frontend.tsx or index.ts are not present in the archive, make sure they aren't found in the DB either
        filenames_to_delete = []

        # Save plugin.json
        plugin_json_instance, _ = PluginSourceFile.objects.update_or_create(
            plugin=plugin,
            filename="plugin.json",
            defaults={
                "source": code.plugin_json,
                "transpiled": None,
                "status": None,
                "error": None,
            },
        )

        # Save frontend.tsx
        frontend_tsx_instance: Optional[PluginSourceFile] = None
        if code.frontend_tsx is not None:
            transpiled = None
            status = None
            error = None
            try:
                transpiled = transpile(code.frontend_tsx, type="site")
                status = PluginSourceFile.Status.TRANSPILED
            except TranspilerResourceError:
                raise
            except Exception as e:
                error = str(e)
                status = PluginSourceFile.Status.ERROR
            frontend_tsx_instance, _ = PluginSourceFile.objects.update_or_create(
                plugin=plugin,
                filename="frontend.tsx",
                defaults={
                    "source": code.frontend_tsx,
                    "transpiled": transpiled,
                    "status": status,
                    "error": error,
                },
            )
        else:
            filenames_to_delete.append("frontend.tsx")

        # Save site.ts
        site_ts_instance: Optional[PluginSourceFile] = None
        if code.site_ts is not None:
            transpiled = None
            status = None
            error = None
            try:
                transpiled = transpile(code.site_ts, type="site")
                status = PluginSourceFile.Status.TRANSPILED
            except TranspilerResourceError:
                raise
            except Exception as e:
                error = str(e)
                status = PluginSourceFile.Status.ERROR

            site_ts_instance, _ = PluginSourceFile.objects.update_or_create(
                plugin=plugin,
                filename="site.ts",
                defaults={
                    "source": code.site_ts,
                    "transpiled": transpiled,
                    "status": status,
                    "error": error,
                },
            )
        else:
            filenames_to_delete.append("site.ts")

        # Save index.ts
        index_ts_instance: Optional[PluginSourceFile] = None
        if code.index_ts is not None:
            # The original name of the file is not preserved, but this greatly simplifies the rest of the code,
            # and we don't need to model the whole filesystem (at this point)
            index_ts_instance, _ = PluginSourceFile.objects.update_or_create(
                plugin=plugin,
                filename="index.ts",
                defaults={
                    "source": code.index_ts,
                    "transpiled": None,
                    "status": None,
                    "error": None,
                },
            )
        else:
            filenames_to_delete.append("index.ts")

        # Make sure files are gone
        PluginSourceFile.objects.filter(plugin=plugin, filename__in=filenames_to_delete).delete()

        # Trigger plugin server reload and code transpilation
        plugin.save()

        return (
            plugin_json_instance,
            index_ts_instance,
            frontend_tsx_instance,
            site_ts_instance,
        )


class PluginSourceFile(UUIDTModel):
    class Meta:
        db_table = "posthog_pluginsourcefile"
        constraints = [models.UniqueConstraint(name="unique_filename_for_plugin", fields=("plugin_id", "filename"))]

    class Status(models.TextChoices):
        LOCKED = "LOCKED", "locked"
        TRANSPILED = "TRANSPILED", "transpiled"
        ERROR = "ERROR", "error"

    plugin = models.ForeignKey("cdp.Plugin", on_delete=models.CASCADE)
    filename = models.CharField(max_length=200, blank=False)
    # "source" can be null if we're only using this model to cache transpiled code from a ".zip"
    source = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=Status, null=True)
    transpiled = models.TextField(blank=True, null=True)
    error = models.TextField(blank=True, null=True)
    updated_at = models.DateTimeField(null=True, blank=True)

    objects: PluginSourceFileManager = PluginSourceFileManager()

    __repr__ = sane_repr("plugin_id", "filename", "status")


@dataclass(frozen=True)
class PluginLogEntry:
    id: UUID
    team_id: int
    plugin_id: int
    plugin_config_id: int
    timestamp: datetime.datetime
    source: PluginLogEntrySource
    type: PluginLogEntryType
    message: str
    instance_id: UUID


@frozen
class PluginLogFilters:
    team_id: Optional[int] = None
    plugin_config_id: Optional[int] = None
    after: Optional[datetime.datetime] = None
    before: Optional[datetime.datetime] = None
    search: Optional[str] = None
    type_filter: tuple[PluginLogEntryType, ...] = ()


def _plugin_log_entries_conditions(filters: PluginLogFilters) -> tuple[str, dict[str, Any]]:
    clickhouse_where_parts: list[str] = []
    clickhouse_kwargs: dict[str, Any] = {}
    if filters.team_id is not None:
        clickhouse_where_parts.append("team_id = %(team_id)s")
        clickhouse_kwargs["team_id"] = filters.team_id
    if filters.plugin_config_id is not None:
        clickhouse_where_parts.append("plugin_config_id = %(plugin_config_id)s")
        clickhouse_kwargs["plugin_config_id"] = filters.plugin_config_id
    if filters.after is not None:
        clickhouse_where_parts.append("timestamp > toDateTime64(%(after)s, 6)")
        clickhouse_kwargs["after"] = filters.after.isoformat().replace("+00:00", "")
    if filters.before is not None:
        clickhouse_where_parts.append("timestamp < toDateTime64(%(before)s, 6)")
        clickhouse_kwargs["before"] = filters.before.isoformat().replace("+00:00", "")
    if filters.search:
        clickhouse_where_parts.append("message ILIKE %(search)s")
        clickhouse_kwargs["search"] = f"%{filters.search}%"
    if filters.type_filter:
        clickhouse_where_parts.append("type in %(types)s")
        clickhouse_kwargs["types"] = list(filters.type_filter)
    return " AND ".join(clickhouse_where_parts), clickhouse_kwargs


def fetch_plugin_log_entries(
    filters: PluginLogFilters, *, limit: Optional[int] = None, offset: int = 0
) -> list[PluginLogEntry]:
    where, clickhouse_kwargs = _plugin_log_entries_conditions(filters)
    clickhouse_kwargs = {**clickhouse_kwargs, "offset": offset}
    limit_clause = ""
    if limit:
        limit_clause = "LIMIT %(limit)s"
        clickhouse_kwargs["limit"] = limit
    # Entries can share a timestamp. The id gives them the same order in every query, so a page
    # boundary between them cannot skip or repeat an entry.
    clickhouse_query = f"""
        SELECT id, team_id, plugin_id, plugin_config_id, timestamp, source, type, message, instance_id FROM plugin_log_entries
        WHERE {where} ORDER BY timestamp DESC, id {limit_clause} OFFSET %(offset)s
    """
    return [PluginLogEntry(*result) for result in cast(list, sync_execute(clickhouse_query, clickhouse_kwargs))]


def count_plugin_log_entries(filters: PluginLogFilters) -> int:
    where, clickhouse_kwargs = _plugin_log_entries_conditions(filters)
    clickhouse_query = f"SELECT count() FROM plugin_log_entries WHERE {where}"
    rows = cast(list, sync_execute(clickhouse_query, clickhouse_kwargs))
    return int(rows[0][0])


@receiver(models.signals.post_save, sender=Organization)
def preinstall_plugins_for_new_organization(sender, instance: Organization, created: bool, **kwargs):
    if created and not is_cloud() and can_install_plugins(instance):
        for plugin_url in settings.PLUGINS_PREINSTALLED_URLS:
            try:
                Plugin.objects.install(
                    organization=instance,
                    plugin_type=Plugin.PluginType.REPOSITORY,
                    url=plugin_url,
                    is_preinstalled=True,
                )
            except Exception as e:
                print(  # noqa: T201 allow print statement
                    f"⚠️ Cannot preinstall plugin from {plugin_url}, skipping it for organization {instance.name}:\n",
                    e,
                )


@mutable_receiver([post_save, post_delete], sender=Plugin)
def plugin_reload_needed(sender, instance, created=None, **kwargs):
    # Newly created plugins don't have a config yet, so no need to reload
    if not created:
        reload_plugins_on_workers()


@mutable_receiver([post_save, post_delete], sender=PluginConfig)
def plugin_config_reload_needed(sender, instance, created=None, **kwargs):
    reload_plugins_on_workers()
    try:
        team = instance.team
    except Team.DoesNotExist:
        team = None
    if team is not None:
        sync_team_inject_web_apps(instance.team)


def sync_team_inject_web_apps(team: Team):
    inject_web_apps = len(get_decide_site_apps(team)) > 0 or len(get_decide_site_functions(team)) > 0
    if inject_web_apps != team.inject_web_apps:
        team.inject_web_apps = inject_web_apps
        team.save(update_fields=["inject_web_apps"])


@mutable_receiver([post_save, post_delete], sender=PluginAttachment)
def plugin_attachement_reload_needed(sender, instance, created=None, **kwargs):
    reload_plugins_on_workers()
