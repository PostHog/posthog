"""Runtime config of the worker, read from the environment. Django settings are in posthog/settings/connector_gateway.py."""

import os
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, cast

from products.warehouse_sources.backend.facade.connector_gateway import ACTIONS, JWT_SECRETS_NAME, parse_signing_keys

DEFAULT_HOST = "0.0.0.0"
DEFAULT_FLIGHT_PORT = 8815
DEFAULT_HTTP_PORT = 8001
DEFAULT_CAPACITY = 4
# A draining worker waits for the longest deadline that any action accepts, plus time for the forkserver to kill a
# call at that deadline and for the worker to send its answer.
DRAIN_MARGIN_SECONDS = 5.0
DEFAULT_DRAIN_SECONDS = max(spec.max_timeout_seconds for spec in ACTIONS.values()) + DRAIN_MARGIN_SECONDS
DEFAULT_WARMUPS = ("http", "postgres")
DEFAULT_CHILD_MEMORY_HEADROOM_MB = 1024
DEFAULT_CHILD_OPEN_FILES = 256

Isolation = Literal["forkserver", "inline"]
_ISOLATIONS: tuple[Isolation, ...] = ("forkserver", "inline")
INSECURE_DEV_NAME = "CONNECTOR_GATEWAY_INSECURE_DEV"
_TRUE_VALUES = {"1", "true", "yes", "on"}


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
    # PEM files for the Flight listener. With neither set, the listener is plaintext gRPC, and the network policy
    # and the per-call token protect the hop. With both set, it serves TLS.
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    # When set, the worker also requires a client certificate signed by this CA (mutual TLS).
    tls_client_ca_file: str | None = None
    # A local-run flag. It never changes the transport or the token checks, and every deployment leaves it off.
    insecure_dev: bool = False
    debug: bool = False

    def __post_init__(self) -> None:
        if not self.jwt_keys:
            raise SettingsError(f"{JWT_SECRETS_NAME} must hold at least one key")
        if self.capacity < 1:
            raise SettingsError(f"capacity must be at least 1, got {self.capacity}")
        if not math.isfinite(self.drain_seconds) or self.drain_seconds < 0:
            raise SettingsError(f"drain_seconds must be a finite number of 0 or more, got {self.drain_seconds}")
        if self.isolation not in _ISOLATIONS:
            raise SettingsError(f"isolation must be one of {_ISOLATIONS}, got {self.isolation!r}")
        if self.forkservers < 1:
            raise SettingsError(f"forkservers must be at least 1, got {self.forkservers}")
        if self.child_memory_headroom_mb < 1 or self.child_open_files < 1:
            raise SettingsError("child_memory_headroom_mb and child_open_files must be at least 1")
        self._check_tls()

    @property
    def tls_enabled(self) -> bool:
        return self.tls_cert_file is not None and self.tls_key_file is not None

    def _check_tls(self) -> None:
        if (self.tls_cert_file is None) != (self.tls_key_file is None):
            raise SettingsError(
                "CONNECTOR_GATEWAY_TLS_CERT_FILE and CONNECTOR_GATEWAY_TLS_KEY_FILE must be set together"
            )
        if self.tls_client_ca_file is not None and not self.tls_enabled:
            raise SettingsError("CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE needs a TLS certificate and key")
        if self.insecure_dev and not self.debug:
            raise SettingsError(f"{INSECURE_DEV_NAME} is for local runs only and needs DEBUG")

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
            load_sources=_flag(environ, "CONNECTOR_GATEWAY_LOAD_SOURCES", True),
            warmups=_names(environ, "CONNECTOR_GATEWAY_WARMUPS", DEFAULT_WARMUPS),
            child_memory_headroom_mb=_int(
                environ, "CONNECTOR_GATEWAY_CHILD_MEMORY_HEADROOM_MB", DEFAULT_CHILD_MEMORY_HEADROOM_MB
            ),
            child_open_files=_int(environ, "CONNECTOR_GATEWAY_CHILD_OPEN_FILES", DEFAULT_CHILD_OPEN_FILES),
            tls_cert_file=environ.get("CONNECTOR_GATEWAY_TLS_CERT_FILE") or None,
            tls_key_file=environ.get("CONNECTOR_GATEWAY_TLS_KEY_FILE") or None,
            tls_client_ca_file=environ.get("CONNECTOR_GATEWAY_TLS_CLIENT_CA_FILE") or None,
            insecure_dev=_bool(environ, INSECURE_DEV_NAME),
            debug=_bool(environ, "DEBUG"),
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


def _bool(environ: Mapping[str, str], name: str) -> bool:
    return environ.get(name, "").strip().lower() in _TRUE_VALUES


def _flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    # Unlike `_bool`, a value that is not a boolean is an error, because this flag turns a default on.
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
