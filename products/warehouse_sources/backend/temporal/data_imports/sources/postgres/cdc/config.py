"""Typed CDC config parsed from ``ExternalDataSource.job_inputs``.

CDC fields (slot name, publication name, management mode, lag thresholds, …) live
in ``source.job_inputs`` (a JSON field) but are NOT part of the user-facing form,
so they don't appear in the auto-generated ``PostgresSourceConfig``. This module
provides a typed wrapper so consumers don't have to do dict access.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from posthog.dataclasses import frozen
from posthog.utils import str_to_bool

from products.warehouse_sources.backend.logic.source_inputs import SourceInputsStore, UnreadableSourceInputsError
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import (
    CDCConfig,
    CDCJobInputsUnreadableError,
    ManagementMode,
    decode_job_inputs,
)

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
    from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.postgres import (
        PostgresSourceConfig,
    )

DEFAULT_LAG_WARNING_THRESHOLD_MB = 512
DEFAULT_LAG_CRITICAL_THRESHOLD_MB = 2048


@frozen
class PostgresSetupNames:
    """The slot and publication a CDC setup request names. None where the request leaves one blank."""

    slot_name: str | None
    publication_name: str | None

    @classmethod
    def from_setup(cls, setup: Mapping[str, Any]) -> PostgresSetupNames:
        return cls(
            slot_name=setup.get("cdc_slot_name") or None,
            publication_name=setup.get("cdc_publication_name") or None,
        )


@frozen
class PostgresCDCTarget:
    """The values a CDC management call reads from the source, resolved before the call.

    A call that takes it opens its connection from these values alone, so it can run in a process
    that has no database access.
    """

    source_id: str
    team_id: int
    config: PostgresSourceConfig = dataclasses.field(repr=False)
    require_ssl: bool
    # The source's stored `cdc_*` inputs, as `PostgresCDCConfig.from_dict` reads them.
    cdc_settings: Mapping[str, Any] = dataclasses.field(default_factory=dict)
    default_schema: str = "public"


@dataclasses.dataclass(frozen=True, kw_only=True)
class PostgresCDCConfig(CDCConfig):
    """Typed view of the CDC-related fields stored in ``source.job_inputs``.

    Inherits the universal CDC fields (management/lag) from ``CDCConfig`` and adds
    the replication slot, the publication and the slot's ``consistent_point``.
    """

    slot_name: str
    publication_name: str
    consistent_point: str | None

    @property
    def stream_name(self) -> str:
        return self.slot_name

    @property
    def stream_resources_configured(self) -> bool:
        return bool(self.slot_name and self.publication_name)

    @classmethod
    def from_dict(cls, job_inputs: Mapping[str, Any] | str | None) -> PostgresCDCConfig:
        ji = decode_job_inputs(job_inputs)
        management_mode: ManagementMode = (
            "self_managed" if ji.get("cdc_management_mode") == "self_managed" else "posthog"
        )
        return cls(
            enabled=str_to_bool(ji.get("cdc_enabled", False)),
            slot_name=ji.get("cdc_slot_name") or "",
            publication_name=ji.get("cdc_publication_name") or "",
            management_mode=management_mode,
            lag_warning_threshold_mb=int(ji.get("cdc_lag_warning_threshold_mb", DEFAULT_LAG_WARNING_THRESHOLD_MB)),
            lag_critical_threshold_mb=int(ji.get("cdc_lag_critical_threshold_mb", DEFAULT_LAG_CRITICAL_THRESHOLD_MB)),
            auto_drop_slot=str_to_bool(ji.get("cdc_auto_drop_slot", True)),
            consistent_point=ji.get("cdc_consistent_point"),
        )

    @classmethod
    def from_source(cls, source: ExternalDataSource) -> PostgresCDCConfig:
        try:
            inputs = SourceInputsStore.load_settings(source)
        except UnreadableSourceInputsError as e:
            raise CDCJobInputsUnreadableError(str(e)) from e
        return cls.from_dict(inputs)
