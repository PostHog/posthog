"""Who authors a report through the report channel.

`emit_report` and `edit_report` read every author-specific value through `ReportAuthor`: the
idempotency scope, the telemetry identity, the preflight gates, and the artefact attribution. Two
authors exist: a scout run (`ScoutRunReportAuthor`) and a project member who files a report through the
report API, usually over the MCP (`UserReportAuthor`). Both implement the same protocol, so neither path
forks on who wrote the report.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Protocol

from posthog.dataclasses import frozen
from posthog.models import Team

from products.signals.backend.daily_limit import team_day_start
from products.signals.backend.models import ArtefactAttribution, SignalReport, SignalScoutRun
from products.signals.backend.scout_experiments import EXPERIMENTS_PROPERTY, FEATURE_PROPERTY_PREFIX
from products.signals.backend.scout_harness.tools.emit import (
    _assert_team_owns_run,
    _preflight_emit_gates,
    _resolve_task_id,
)
from products.tasks.backend.facade import api as tasks_facade
from products.tasks.backend.facade.contracts import SandboxBoundRun


class ReportAuthor(Protocol):
    @property
    def scout_run(self) -> SignalScoutRun | None:
        """The run behind the report. It feeds the run's report and edit tallies, the provenance note,
        the `task_run` artefact, the scout's configured Slack destination, private trial capture, and
        the in-progress check that an edit runs under the run's lock. None when no scout run authors
        the report, which skips all of them."""
        ...

    @property
    def skill_name(self) -> str | None:
        """The skill whose owners get reviewer provenance stamps. None stamps no one."""
        ...

    @property
    def user_id(self) -> int | None:
        """The project member who filed the report by hand, or None for a scout. A set value stores the
        report as `user_authored`, which keeps automatic start off, and skips the repository selection
        sandbox."""
        ...

    @property
    def idempotency_scope(self) -> str:
        """The prefix of the stored emit key. A retry resolves to the first report only inside one
        scope, so two authors never replay each other's reports."""
        ...

    @property
    def distinct_id(self) -> str:
        """The distinct id of the customer-facing copy of the report events."""
        ...

    def event_properties(self) -> dict[str, Any]: ...

    def log_extra(self) -> dict[str, Any]: ...

    def assert_owned_by(self, team: Team) -> None: ...

    def preflight_skip_reason(self, team: Team) -> str | None:
        """The `skipped_reason` of the first gate that drops the emit, or None. Reads the DB, so call
        it on a sync thread."""
        ...

    def attribution(self) -> ArtefactAttribution:
        """Who the report's artefacts are attributed to. Reads the DB, so call it on a sync thread."""
        ...


# Run dimensions a report event copies from the run that wrote it. Every `$feature/<flag_key>` key is
# copied too, so a report carries the experiment variants of its run.
_RUN_METADATA_EVENT_KEYS = frozenset(
    {"experiment_key", "experiment_variant", EXPERIMENTS_PROPERTY, "runtime", "model", "service_tier"}
)


@frozen
class ScoutRunReportAuthor:
    run: SignalScoutRun

    @property
    def scout_run(self) -> SignalScoutRun | None:
        return self.run

    @property
    def skill_name(self) -> str | None:
        return self.run.skill_name

    @property
    def user_id(self) -> int | None:
        return None

    @property
    def idempotency_scope(self) -> str:
        # Stored keys and event uuids hash this value. Changing its format lets a retry that crosses
        # a deploy author a second report and fire a second customer-facing event.
        return str(self.run.id)

    @property
    def distinct_id(self) -> str:
        return f"signals_scout:{self.run.skill_name}"

    def event_properties(self) -> dict[str, Any]:
        """Shared dimensions for the report-channel lifecycle events, mirroring the `signals_scout_run_*`
        events so the two join on `run_id` / `task_run_id` — a report event sits under the run that authored
        it. All fields are plain columns on the bridge row (no FK query)."""
        metadata = self.run.metadata or {}
        return {
            **{
                key: value
                for key, value in metadata.items()
                if key in _RUN_METADATA_EVENT_KEYS or key.startswith(FEATURE_PROPERTY_PREFIX)
            },
            "skill_name": self.run.skill_name,
            "skill_version": self.run.skill_version,
            "scout_config_id": str(self.run.scout_config_id) if self.run.scout_config_id else None,
            "run_id": str(self.run.id),
            "task_run_id": str(self.run.task_run_id) if self.run.task_run_id else None,
        }

    def log_extra(self) -> dict[str, Any]:
        return {"run_id": str(self.run.id), "skill_name": self.run.skill_name}

    def assert_owned_by(self, team: Team) -> None:
        _assert_team_owns_run(team, self.run)

    def preflight_skip_reason(self, team: Team) -> str | None:
        return _preflight_emit_gates(team, self.run)

    def attribution(self) -> ArtefactAttribution:
        task_id = _resolve_task_id(self.run)
        return ArtefactAttribution.from_task(task_id) if task_id is not None else ArtefactAttribution.system()


USER_REPORT_DAILY_LIMIT = 20
USER_REPORT_DAILY_LIMIT_REASON = "user_daily_report_limit"
AI_PROCESSING_NOT_APPROVED_REASON = "ai_processing_not_approved"

# Origins of tasks a person starts directly and waits on. A report such a task files is the person's own
# act, so it counts as theirs. Every other origin is refused, including one added to tasks later, so
# scouts keep their own report tool and a report cannot start a run that files more reports.
# `slack` is not listed: the Slack app also starts a task on an untagged post nobody asked it to answer,
# and neither the task nor its run records which kind it is.
REPORT_FILING_TASK_ORIGINS = frozenset(
    {
        tasks_facade.TaskOriginProduct.USER_CREATED,
        tasks_facade.TaskOriginProduct.POSTHOG_AI,
    }
)


def task_run_may_file_user_report(run: SandboxBoundRun) -> bool:
    return (
        run.origin_product in REPORT_FILING_TASK_ORIGINS and not run.started_by_agent and run.source_report_id is None
    )


def user_reports_created_today(team: Team, user_id: int) -> int:
    """Reports this member filed by hand since the start of the project's day. Suppressed and deleted
    reports count too, because each one already paid for a safety judge call."""
    return SignalReport.objects.filter(
        team_id=team.id, created_by_id=user_id, user_authored=True, created_at__gte=team_day_start(team)
    ).count()


def user_report_limit_resets_at(team: Team) -> datetime:
    return team_day_start(team) + timedelta(days=1)


@frozen
class UserReportAuthor:
    """A project member who files a report through `POST /signals/reports/`.

    The scout source toggle and scout configs do not apply: they control scouts, not a person.
    Ownership needs no check, because the viewset already scopes the request to the team.
    `filed_from` is the task run the member asked to file the report, when one did."""

    user_id: int
    user_distinct_id: str
    request_attribution: ArtefactAttribution
    client_name: str | None = None
    filed_from: SandboxBoundRun | None = None

    @property
    def scout_run(self) -> SignalScoutRun | None:
        return None

    @property
    def skill_name(self) -> str | None:
        return None

    @property
    def idempotency_scope(self) -> str:
        # Stored keys and event uuids hash this value, so changing its format breaks retries across a deploy.
        return f"user:{self.user_id}"

    @property
    def distinct_id(self) -> str:
        return self.user_distinct_id

    def event_properties(self) -> dict[str, Any]:
        properties: dict[str, Any] = {"author_type": "user", "filed_from_task": self.filed_from is not None}
        if self.client_name:
            properties["mcp_client_name"] = self.client_name
        if self.filed_from is not None:
            properties["task_id"] = str(self.filed_from.task_id)
            properties["task_run_id"] = str(self.filed_from.run_id)
            properties["task_origin_product"] = self.filed_from.origin_product
        return properties

    def log_extra(self) -> dict[str, Any]:
        extra: dict[str, Any] = {"author_type": "user", "user_id": self.user_id}
        if self.filed_from is not None:
            extra["task_run_id"] = str(self.filed_from.run_id)
        return extra

    def assert_owned_by(self, team: Team) -> None:
        return None

    def preflight_skip_reason(self, team: Team) -> str | None:
        if not team.organization.is_ai_data_processing_approved:
            return AI_PROCESSING_NOT_APPROVED_REASON
        if user_reports_created_today(team, self.user_id) >= USER_REPORT_DAILY_LIMIT:
            return USER_REPORT_DAILY_LIMIT_REASON
        return None

    def attribution(self) -> ArtefactAttribution:
        return self.request_attribution
