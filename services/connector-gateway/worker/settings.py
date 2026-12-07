"""Runtime config of the worker, read from the environment. Django settings are in posthog/settings/connector_gateway.py."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from products.warehouse_sources.backend.facade.connector_gateway import ACTIONS, JWT_SECRETS_NAME, parse_signing_keys

DEFAULT_HOST = "0.0.0.0"
DEFAULT_FLIGHT_PORT = 8815
DEFAULT_HTTP_PORT = 8001
DEFAULT_CAPACITY = 4
# A draining worker waits for the slowest action to finish.
DEFAULT_DRAIN_SECONDS = max(spec.timeout_seconds for spec in ACTIONS.values())
DEFAULT_WARMUPS = ("http", "postgres")
DEFAULT_CHILD_MEMORY_HEADROOM_MB = 1024
DEFAULT_CHILD_OPEN_FILES = 256

Isolation = Literal["forkserver", "inline"]
_ISOLATIONS: tuple[Isolation, ...] = ("forkserver", "inline")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True, kw_only=True, slots=True)
class WorkerSettings:
    flight_host: str = DEFAULT_HOST
    flight_port: int = DEFAULT_FLIGHT_PORT
    http_host: str = DEFAULT_HOST
    http_port: int = DEFAULT_HTTP_PORT
    # The number of calls that run at the same time. A call over the limit gets a `busy` error at once.
    capacity: int = DEFAULT_CAPACITY
    # How long a draining worker waits for the calls in flight before it stops.
    drain_seconds: float = DEFAULT_DRAIN_SECONDS
    jwt_keys: list[str] = field(repr=False)
    # `forkserver` runs each call in its own child process. `inline` runs it in the Flight process, for local runs
    # on a machine without Linux.
    isolation: Isolation = "forkserver"
    forkservers: int = 1
    # Set up Django and import every source before the first call. Tests turn it off.
    load_sources: bool = True
    warmups: tuple[str, ...] = DEFAULT_WARMUPS
    child_memory_headroom_mb: int = DEFAULT_CHILD_MEMORY_HEADROOM_MB
    child_open_files: int = DEFAULT_CHILD_OPEN_FILES

    def __post_init__(self) -> None:
        if not self.jwt_keys:
            raise SettingsError(f"{JWT_SECRETS_NAME} must hold at least one key")
        if self.capacity < 1:
            raise SettingsError(f"capacity must be at least 1, got {self.capacity}")
        if self.drain_seconds < 0:
            raise SettingsError(f"drain_seconds must not be negative, got {self.drain_seconds}")
        if self.isolation not in _ISOLATIONS:
            raise SettingsError(f"isolation must be one of {_ISOLATIONS}, got {self.isolation!r}")
        if self.forkservers < 1:
            raise SettingsError(f"forkservers must be at least 1, got {self.forkservers}")
        if self.child_memory_headroom_mb < 1 or self.child_open_files < 1:
            raise SettingsError("child_memory_headroom_mb and child_open_files must be at least 1")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] = os.environ) -> "WorkerSettings":
        return cls(
            flight_host=environ.get("CONNECTOR_GATEWAY_FLIGHT_HOST", DEFAULT_HOST),
            flight_port=_int(environ, "CONNECTOR_GATEWAY_FLIGHT_PORT", DEFAULT_FLIGHT_PORT),
            http_host=environ.get("CONNECTOR_GATEWAY_HTTP_HOST", DEFAULT_HOST),
            http_port=_int(environ, "CONNECTOR_GATEWAY_HTTP_PORT", DEFAULT_HTTP_PORT),
            capacity=_int(environ, "CONNECTOR_GATEWAY_CAPACITY", DEFAULT_CAPACITY),
            drain_seconds=_float(environ, "CONNECTOR_GATEWAY_DRAIN_SECONDS", DEFAULT_DRAIN_SECONDS),
            jwt_keys=parse_signing_keys(environ.get(JWT_SECRETS_NAME, "")),
            isolation=cast(Isolation, environ.get("CONNECTOR_GATEWAY_ISOLATION") or "forkserver"),
            forkservers=_int(environ, "CONNECTOR_GATEWAY_FORKSERVERS", 1),
            load_sources=_bool(environ, "CONNECTOR_GATEWAY_LOAD_SOURCES", True),
            warmups=_names(environ, "CONNECTOR_GATEWAY_WARMUPS", DEFAULT_WARMUPS),
            child_memory_headroom_mb=_int(
                environ, "CONNECTOR_GATEWAY_CHILD_MEMORY_HEADROOM_MB", DEFAULT_CHILD_MEMORY_HEADROOM_MB
            ),
            child_open_files=_int(environ, "CONNECTOR_GATEWAY_CHILD_OPEN_FILES", DEFAULT_CHILD_OPEN_FILES),
        )


def _int(environ: Mapping[str, str], name: str, default: int) -> int:
    value = environ.get(name)
    if value is None or value == "":
        return default
    try:
        return int(value)
    except ValueError as error:
        raise SettingsError(f"{name} must be an integer, got {value!r}") from error


def _float(environ: Mapping[str, str], name: str, default: float) -> float:
    value = environ.get(name)
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError as error:
        raise SettingsError(f"{name} must be a number, got {value!r}") from error


def _bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    value = environ.get(name)
    if value is None or value == "":
        return default
    if value.lower() in ("1", "true", "yes"):
        return True
    if value.lower() in ("0", "false", "no"):
        return False
    raise SettingsError(f"{name} must be true or false, got {value!r}")


def _names(environ: Mapping[str, str], name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    # Unset means the default. Set and empty means none.
    value = environ.get(name)
    if value is None:
        return default
    return tuple(part.strip() for part in value.split(",") if part.strip())
