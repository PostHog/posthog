"""Runtime config of the worker, read from the environment. Django settings are in posthog/settings/connector_gateway.py."""

import os
import math
from collections.abc import Mapping
from dataclasses import dataclass, field

from products.warehouse_sources.backend.facade.connector_gateway import JWT_SECRETS_NAME, parse_signing_keys

DEFAULT_HOST = "0.0.0.0"
DEFAULT_FLIGHT_PORT = 8815
DEFAULT_HTTP_PORT = 8001
DEFAULT_CAPACITY = 4
DEFAULT_DRAIN_SECONDS = 30.0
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
    # How long a draining worker waits for the calls in flight before it stops.
    drain_seconds: float = DEFAULT_DRAIN_SECONDS
    jwt_keys: list[str] = field(repr=False)
    # PEM files for the Flight listener. Calls carry resolved credentials, so the worker serves TLS only,
    # unless `insecure_dev` is set for a local run.
    tls_cert_file: str | None = None
    tls_key_file: str | None = None
    # When set, the worker also requires a client certificate signed by this CA (mutual TLS).
    tls_client_ca_file: str | None = None
    insecure_dev: bool = False
    debug: bool = False

    def __post_init__(self) -> None:
        if not self.jwt_keys:
            raise SettingsError(f"{JWT_SECRETS_NAME} must hold at least one key")
        if self.capacity < 1:
            raise SettingsError(f"capacity must be at least 1, got {self.capacity}")
        if not math.isfinite(self.drain_seconds) or self.drain_seconds < 0:
            raise SettingsError(f"drain_seconds must be a finite number of 0 or more, got {self.drain_seconds}")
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
        if not self.tls_enabled and not self.insecure_dev:
            raise SettingsError(
                "the worker serves TLS only: set CONNECTOR_GATEWAY_TLS_CERT_FILE and CONNECTOR_GATEWAY_TLS_KEY_FILE, "
                f"or {INSECURE_DEV_NAME}=1 with DEBUG=1 for a local run"
            )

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
