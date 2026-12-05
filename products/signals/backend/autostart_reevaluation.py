"""Start the fix-ready reports a project already has when it turns pull request generation on.

Auto-start otherwise runs only when a report changes, so a report that was ready while PRs were
off would wait for a new research pass, a reviewer edit, or a click on Implement.
"""

from functools import partial

from django.db import transaction

import structlog
from asgiref.sync import async_to_sync

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.dataclasses import frozen

from products.signals.backend.models import (
    AutonomyPriority,
    SignalReport,
    SignalTeamConfig,
    effective_autostart_priority,
)
from products.signals.backend.report_generation.research import ActionabilityChoice
from products.signals.backend.task_run_artefacts import SIGNALS_PRODUCT, TASK_RUN_TYPE_IMPLEMENTATION

logger = structlog.get_logger(__name__)

# Each started report is a billable run, so one settings change starts at most this many. Reports
# past the limit still start on their next research pass, reviewer edit, or by hand.
AUTOSTART_REEVALUATION_LIMIT = 10
# Some candidates already have an implementation run, so read more rows than the limit.
_CANDIDATE_ROWS = AUTOSTART_REEVALUATION_LIMIT * 5


@frozen
class AutostartSetting:
    enabled: bool
    threshold: AutonomyPriority

    @classmethod
    def of(cls, config: SignalTeamConfig | None) -> "AutostartSetting":
        # Only an explicit False turns auto-start off, as in `maybe_autostart_implementation_task`.
        enabled = config is None or config.autostart_enabled is not False
        return cls(enabled=enabled, threshold=effective_autostart_priority(config))

    def widens(self, before: "AutostartSetting") -> bool:
        if not self.enabled:
            return False
        if not before.enabled:
            return True
        return AutonomyPriority.values.index(self.threshold) > AutonomyPriority.values.index(before.threshold)


def schedule_autostart_reevaluation(*, team_id: int) -> None:
    from products.signals.backend.tasks import reevaluate_team_autostart  # noqa: PLC0415

    transaction.on_commit(partial(reevaluate_team_autostart.delay, team_id=team_id), robust=True)


def start_ready_reports(*, team_id: int) -> list[str]:
    """Run auto-start for the ready reports that the project threshold now covers. Returns the ids tried.

    Auto-start keeps every gate (trial, spend limit, runner, link gates) and is idempotent, so a
    report that started in the meantime starts nothing new.
    """
    from products.signals.backend.auto_start import maybe_autostart_from_report_artefacts  # noqa: PLC0415

    # Read again: the setting can change between the commit and this task.
    setting = AutostartSetting.of(SignalTeamConfig.objects.filter(team_id=team_id).first())
    if not setting.enabled:
        return []
    candidate_ids = [
        str(pk)
        for pk in SignalReport.objects.using("default")
        .filter(
            team_id=team_id,
            status=SignalReport.Status.READY,
            latest_actionability=ActionabilityChoice.IMMEDIATELY_ACTIONABLE.value,
            user_authored=False,
            priority_sort_rank__lte=AutonomyPriority.values.index(setting.threshold),
        )
        .exclude(latest_already_addressed=True)
        .order_by("priority_sort_rank", "-first_visible_at")
        .values_list("id", flat=True)[:_CANDIDATE_ROWS]
    ]
    runs = SignalReport.associated_task_runs_for_reports(
        report_ids=candidate_ids, team_id=team_id, product=SIGNALS_PRODUCT, type=TASK_RUN_TYPE_IMPLEMENTATION
    )
    report_ids = [report_id for report_id in candidate_ids if not runs.get(report_id)][:AUTOSTART_REEVALUATION_LIMIT]
    started = 0
    for report_id in report_ids:
        try:
            outcome = async_to_sync(maybe_autostart_from_report_artefacts)(
                team_id=team_id, report_id=report_id, ch_user=ClickHouseUser.SIGNALS
            )
        except Exception:
            # One report that fails to start must not hold back the others.
            logger.exception("signals.autostart_reevaluation.report_failed", report_id=report_id, team_id=team_id)
            continue
        started += outcome.status == "started"
    logger.info("signals.autostart_reevaluation.finished", team_id=team_id, evaluated=len(report_ids), started=started)
    return report_ids
