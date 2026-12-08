"""Plugs materialization failure alerts into the alerts platform, which imports no source. Called from `ready()`."""

from products.alerts_platform.backend.facade.contracts import SourceConfigSpec, SourceKind
from products.alerts_platform.backend.facade.delivery import register_source_describer
from products.alerts_platform.backend.facade.source_configs import register_source_config
from products.data_modeling.backend.alerts.wording import describe_transition


def load_alert_config() -> SourceConfigSpec:
    from products.data_modeling.backend.alerts.source_config import (  # noqa: PLC0415 - keeps models and the platform API off the startup path
        DATA_MODELING_ALERT_CONFIG,
    )

    return DATA_MODELING_ALERT_CONFIG


def register_alerts() -> None:
    register_source_describer(SourceKind.DATA_MODELING, describe_transition)
    register_source_config(SourceKind.DATA_MODELING, load_alert_config)
