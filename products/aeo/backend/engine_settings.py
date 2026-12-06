"""Which answer engines a project runs, and how often.

A project only has rows for the engines someone changed; every other engine runs with its default
from `ENGINE_SPECS`. An engine this deployment cannot run (no API key, or a gate that is off) never
runs, whatever its setting says. An engine limited to some projects is not listed for any other
project, so there it can neither be turned on nor run.
"""

from __future__ import annotations

import structlog

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id
from posthog.models.team import Team
from posthog.ph_client import feature_enabled_or_false

from products.aeo.backend.engines import ENGINE_SPECS, ENGINE_SPECS_BY_ID, CitationEngine, EngineSpec, RevocableEngine
from products.aeo.backend.facade.contracts import (
    CheckFrequency,
    EngineNotFoundError,
    EngineSetting,
    EngineSettingUpdate,
)
from products.aeo.backend.models import AEOEngineSetting

logger = structlog.get_logger(__name__)

PERIOD_DAYS: dict[CheckFrequency, int] = {CheckFrequency.EVERY_3_DAYS: 3, CheckFrequency.WEEKLY: 7}


@frozen
class EngineSchedule:
    daily: tuple[CitationEngine, ...]
    weekly: tuple[CitationEngine, ...]
    periods: dict[str, int]


def _flag_enabled(team_id: int, flag: str) -> bool:
    """Evaluated per project and organization, like the run's own gate. Fails closed: when the answer cannot be
    read the engine stays out, because it would make a paid call to a third party."""
    try:
        # The project that owns the settings and prompts, so a child environment cannot pass the gate for its parent.
        team = Team.objects.only("uuid", "organization_id").get(id=resolve_effective_team_id(team_id))
        return feature_enabled_or_false(
            flag,
            str(team.uuid),
            groups={"organization": str(team.organization_id), "project": str(team.id)},
            group_properties={
                "organization": {"id": str(team.organization_id)},
                "project": {"id": str(team.id)},
            },
            send_feature_flag_events=False,
        )
    except Exception:
        logger.warning("aeo_engine_flag_check_failed", team_id=team_id, flag=flag, exc_info=True)
        return False


def team_engine_specs(team_id: int) -> list[EngineSpec]:
    """The engines the project can see, in display order: every engine without a flag, and the flagged ones the
    project is in."""
    flags = {spec.feature_flag for spec in ENGINE_SPECS if spec.feature_flag is not None}
    enabled_flags = {flag for flag in flags if _flag_enabled(team_id, flag)}
    return [spec for spec in ENGINE_SPECS if spec.feature_flag is None or spec.feature_flag in enabled_flags]


def list_engine_settings(team_id: int) -> list[EngineSetting]:
    rows = {row.engine: row for row in AEOEngineSetting.objects.for_team(team_id)}
    settings_list: list[EngineSetting] = []
    for spec in team_engine_specs(team_id):
        row = rows.get(spec.engine)
        settings_list.append(
            EngineSetting(
                engine=spec.engine,
                mode=spec.mode,
                available=spec.is_configured(),
                enabled=row.enabled if row else spec.default_enabled,
                frequency=CheckFrequency(row.frequency) if row else CheckFrequency.DAILY,
            )
        )
    return settings_list


def update_engine_setting(team_id: int, engine: str, change: EngineSettingUpdate) -> EngineSetting:
    """Raises EngineNotFoundError for an engine id this product does not know, or one limited to other
    projects."""
    spec = ENGINE_SPECS_BY_ID.get(engine)
    if spec is None:
        raise EngineNotFoundError(engine)
    current = next((setting for setting in list_engine_settings(team_id) if setting.engine == engine), None)
    if current is None:
        raise EngineNotFoundError(engine)
    enabled = current.enabled if change.enabled is None else change.enabled
    frequency = current.frequency if change.frequency is None else change.frequency
    # Only the fields the change names are written to an existing row. A value read above can be stale by now, and
    # writing it back could undo another person's change, such as turning the engine off.
    changed: dict[str, object] = {}
    if change.enabled is not None:
        changed["enabled"] = change.enabled
    if change.frequency is not None:
        changed["frequency"] = change.frequency.value
    row, _ = AEOEngineSetting.objects.for_team(team_id).update_or_create(
        engine=engine,
        defaults=changed,
        create_defaults={
            "team_id": resolve_effective_team_id(team_id),
            "enabled": enabled,
            "frequency": frequency.value,
        },
    )
    return EngineSetting(
        engine=engine,
        mode=spec.mode,
        available=spec.is_configured(),
        enabled=row.enabled,
        frequency=CheckFrequency(row.frequency),
    )


def _runnable(engine: str) -> CitationEngine | None:
    """An engine limited to some projects runs only if a run can revoke it, so closing its gate stops the calls of a
    run in progress."""
    spec = ENGINE_SPECS_BY_ID[engine]
    built = spec.build()
    if spec.feature_flag is not None and not isinstance(built, RevocableEngine):
        logger.error("aeo_flagged_engine_not_revocable", engine=engine)
        return None
    return built


def engine_schedule(team_id: int) -> EngineSchedule:
    """The engines the project runs, split by frequency, among the ones this deployment can run."""
    enabled = [setting for setting in list_engine_settings(team_id) if setting.enabled and setting.available]
    built = {s.engine: engine for s in enabled if (engine := _runnable(s.engine)) is not None}
    runnable = [s for s in enabled if s.engine in built]
    spread = [s for s in runnable if s.frequency in PERIOD_DAYS]
    return EngineSchedule(
        daily=tuple(built[s.engine] for s in runnable if s.frequency == CheckFrequency.DAILY),
        weekly=tuple(built[s.engine] for s in spread),
        periods={s.engine: PERIOD_DAYS[s.frequency] for s in spread},
    )
