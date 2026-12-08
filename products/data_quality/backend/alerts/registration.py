"""Plugs data quality alerts into the alerts platform, which imports no source. Called from `ready()`."""

from products.alerts_platform.backend.facade.contracts import SourceConfigSpec, SourceKind
from products.alerts_platform.backend.facade.delivery import register_source_describer
from products.alerts_platform.backend.facade.source_configs import register_source_config

from .wording import describe_transition


def load_alert_config() -> SourceConfigSpec:
    from .source_config import (  # noqa: PLC0415 - keeps pydantic models and the ORM off the startup path
        DATA_QUALITY_ALERT_CONFIG,
    )

    return DATA_QUALITY_ALERT_CONFIG


def register() -> None:
    register_source_describer(SourceKind.DATA_QUALITY, describe_transition)
    register_source_config(SourceKind.DATA_QUALITY, load_alert_config)
