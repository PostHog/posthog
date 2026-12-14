from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

from pydantic import JsonValue

from posthog.hogql import ast
from posthog.hogql.query import execute_hogql_query

from posthog.clickhouse.client.connection import Workload
from posthog.models import Team, User
from posthog.models.scoping import team_scope

from products.demo.backend.facade.api import infer_taxonomy_for_team
from products.error_tracking.backend.facade.testing import (
    create_issue,
    create_issue_fingerprint,
    sync_issue_to_clickhouse,
)
from products.posthog_ai.evals.error_tracking.seeders import _build_exception_properties
from products.signals.backend.artefact_attribution import ArtefactAttribution
from products.signals.backend.models import SignalReport
from products.signals.backend.scout_harness.config_registry import GENERAL_SCOUT_SKILL_NAME
from products.signals.backend.scout_harness.tools.scratchpad import remember
from products.signals.backend.scout_report.persistence import ScoutReportSignal, create_scout_report
from products.tasks.backend.facade.agents import CustomPromptSandboxContext
from products.warehouse_sources.backend.facade.api import all_queryable_table_names, soft_delete_tables

from .first_report_seeders import insert_events
from .world_synthesizer import SynthWorld, WorldEvent, WorldSpec, synthesize_world


def _with_exception_payload(world: SynthWorld, issue_id: str) -> list[WorldEvent]:
    planted = world.exception
    if planted is None:
        return list(world.events)
    payload = {
        "type": planted.type,
        "value": planted.value,
        "url": planted.url,
        "source": "https://hedgebox.net/static/app.js",
        "function": planted.function,
        "fingerprint": planted.fingerprint,
    }
    return [
        replace(
            event,
            properties={
                **_build_exception_properties(payload, issue_id, str(event.properties["$session_id"])),
                **event.properties,
            },
        )
        if event.event == "$exception"
        else event
        for event in world.events
    ]


def _seed_inbox(team: Team, world: SynthWorld, anchor: datetime) -> dict[str, str]:
    report_ids: dict[str, str] = {}
    for report in world.reports:
        persisted = create_scout_report(
            team_id=team.id,
            title=report.title,
            summary=report.summary,
            signals=[ScoutReportSignal(description=report.summary, source_id="seeded-observation", weight=1.0)],
            attribution=ArtefactAttribution.system(),
            # The embedding pipeline is not part of the eval stack, so the scout finds this report by listing the inbox.
            emit_signals=False,
        )
        created_at = anchor - timedelta(days=report.created_days_ago) + timedelta(hours=9)
        SignalReport.objects.filter(team_id=team.id, id=persisted.report_id).update(
            created_at=created_at, first_visible_at=created_at
        )
        report_ids["covering" if report.covers_finding else "unrelated"] = str(persisted.report_id)
    return report_ids


def _assert_queryable(team: Team, world: SynthWorld) -> None:
    wanted = sorted({event.event for event in world.events})
    seeded = {event.distinct_id for event in world.events}
    result = execute_hogql_query(
        """SELECT event, count() FROM events
           WHERE timestamp >= now() - INTERVAL {days} DAY AND timestamp < now()
           AND event IN {events} AND distinct_id IN {people} GROUP BY event""",
        team=team,
        workload=Workload.OFFLINE,
        placeholders={
            "days": ast.Constant(value=world.spec.history_days + 1),
            "events": ast.Constant(value=wanted),
            "people": ast.Constant(value=sorted(seeded)),
        },
    )
    expected: dict[str, int] = {}
    for event in world.events:
        expected[event.event] = expected.get(event.event, 0) + 1
    if {str(row[0]): int(row[1]) for row in result.results} != expected:
        raise RuntimeError("The world's events are not queryable")


def seed_world(context: CustomPromptSandboxContext, *, spec: WorldSpec) -> dict[str, JsonValue]:
    team = Team.objects.select_related("organization").get(id=context.team_id)
    # Harness labels name the scenario; the scout must discover it from project data.
    team.organization.name = "Hedgebox"
    team.organization.save(update_fields=["name"])
    User.objects.filter(id=context.user_id).update(email=f"analyst-{context.user_id}@hedgebox.example")
    anchor = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    world = synthesize_world(spec, anchor)
    if world.system_rows:
        raise NotImplementedError(f"No seeder for the project objects of a {spec.finding} world")
    # The copied warehouse CSVs are immutable snapshots and would contradict this world's event history.
    soft_delete_tables(team.id, list(all_queryable_table_names(team.id).values()))
    issue_id: str | None = None
    if world.exception is not None:
        issue_uuid = create_issue(team_id=team.id, name=world.exception.issue_name)
        create_issue_fingerprint(
            team_id=team.id,
            issue_id=issue_uuid,
            fingerprint=world.exception.fingerprint,
            first_seen=min(event.timestamp for event in world.events if event.event == "$exception"),
        )
        sync_issue_to_clickhouse(team_id=team.id, issue_id=issue_uuid)
        issue_id = str(issue_uuid)
    insert_events(team, _with_exception_payload(world, issue_id or ""))
    team.ingested_event = True
    team.completed_snippet_onboarding = True
    team.has_completed_onboarding_for = {
        **(team.has_completed_onboarding_for or {}),
        "product_analytics": True,
        "web_analytics": True,
        "error_tracking": True,
    }
    team.save(update_fields=["ingested_event", "completed_snippet_onboarding", "has_completed_onboarding_for"])
    infer_taxonomy_for_team(team.id)
    _assert_queryable(team, world)
    report_ids = _seed_inbox(team, world, anchor)
    with team_scope(team.id):
        for entry in world.scratchpad:
            remember(
                team_id=team.id,
                key=entry.key,
                content=entry.content.format(report_id=report_ids.get("covering", "")),
                # Seeded memory has no run to name, and the scout must read it as its own.
                identity=GENERAL_SCOUT_SKILL_NAME,
            )
    key = asdict(world.key)
    key["onset"] = world.key.onset.isoformat() if world.key.onset else None
    return {
        "world": spec.name,
        "key": key,
        "anchor": anchor.isoformat(),
        "issue_id": issue_id,
        "seeded_report_ids": dict(report_ids.items()),
        "seeded_scratchpad_keys": [entry.key for entry in world.scratchpad],
    }
