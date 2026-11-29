"""Which answer engines a project runs, and how often.

A project only has rows for the engines someone changed; every other engine runs with its default
from `ENGINE_SPECS`. An engine this deployment cannot run (no API key, or a gate that is off) never
runs, whatever its setting says.
"""

from __future__ import annotations

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id

from products.aeo.backend.engines import ENGINE_SPECS, ENGINE_SPECS_BY_ID, CitationEngine, EngineSpec
from products.aeo.backend.facade.contracts import (
    CheckFrequency,
    EngineNotFoundError,
    EngineOptions,
    EngineOptionsError,
    EngineSetting,
    EngineSettingUpdate,
    SearchContextSize,
)
from products.aeo.backend.models import AEOEngineSetting

PERIOD_DAYS: dict[CheckFrequency, int] = {CheckFrequency.EVERY_3_DAYS: 3, CheckFrequency.WEEKLY: 7}


@frozen
class EngineSchedule:
    daily: tuple[CitationEngine, ...]
    weekly: tuple[CitationEngine, ...]
    periods: dict[str, int]


def list_engine_settings(team_id: int) -> list[EngineSetting]:
    rows = {row.engine: row for row in AEOEngineSetting.objects.for_team(team_id)}
    settings_list: list[EngineSetting] = []
    for spec in ENGINE_SPECS:
        row = rows.get(spec.engine)
        settings_list.append(
            EngineSetting(
                engine=spec.engine,
                mode=spec.mode,
                available=spec.is_configured(),
                enabled=row.enabled if row else spec.default_enabled,
                frequency=CheckFrequency(row.frequency) if row else CheckFrequency.DAILY,
                options=_options(row.options if row else {}) if spec.build_with_options else None,
            )
        )
    return settings_list


def _options(stored: dict) -> EngineOptions:
    size = stored.get("search_context_size")
    return EngineOptions(
        consumer_instructions=bool(stored.get("consumer_instructions", False)),
        user_country=stored.get("user_country"),
        search_context_size=SearchContextSize(size) if size else None,
    )


def _stored(options: EngineOptions) -> dict:
    return {
        key: value
        for key, value in (
            ("consumer_instructions", options.consumer_instructions or None),
            ("user_country", options.user_country),
            ("search_context_size", options.search_context_size.value if options.search_context_size else None),
        )
        if value is not None
    }


def update_engine_setting(team_id: int, engine: str, change: EngineSettingUpdate) -> EngineSetting:
    """Raises EngineNotFoundError for an engine id this product does not know, and EngineOptionsError for
    options sent to an engine that takes none."""
    spec = ENGINE_SPECS_BY_ID.get(engine)
    if spec is None:
        raise EngineNotFoundError(engine)
    if change.options is not None and spec.build_with_options is None:
        raise EngineOptionsError(f"The {engine} engine takes no options.")
    current = next(setting for setting in list_engine_settings(team_id) if setting.engine == engine)
    enabled = current.enabled if change.enabled is None else change.enabled
    frequency = current.frequency if change.frequency is None else change.frequency
    options = current.options if change.options is None else change.options
    values = {"enabled": enabled, "frequency": frequency.value, "options": _stored(options) if options else {}}
    AEOEngineSetting.objects.for_team(team_id).update_or_create(
        engine=engine,
        defaults=values,
        create_defaults={"team_id": resolve_effective_team_id(team_id), **values},
    )
    return EngineSetting(
        engine=engine,
        mode=spec.mode,
        available=spec.is_configured(),
        enabled=enabled,
        frequency=frequency,
        options=options,
    )


def engine_schedule(team_id: int) -> EngineSchedule:
    """The engines the project runs, split by frequency, among the ones this deployment can run."""
    enabled = [setting for setting in list_engine_settings(team_id) if setting.enabled and setting.available]
    spread = [s for s in enabled if s.frequency in PERIOD_DAYS]
    return EngineSchedule(
        daily=tuple(_build(s) for s in enabled if s.frequency == CheckFrequency.DAILY),
        weekly=tuple(_build(s) for s in spread),
        periods={s.engine: PERIOD_DAYS[s.frequency] for s in spread},
    )


def _build(setting: EngineSetting) -> CitationEngine:
    spec: EngineSpec = ENGINE_SPECS_BY_ID[setting.engine]
    if spec.build_with_options is not None and setting.options is not None:
        return spec.build_with_options(setting.options)
    return spec.build()
