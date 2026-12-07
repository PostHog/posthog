from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import field
from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, F, Func, JSONField, OuterRef, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

import structlog
from asgiref.sync import async_to_sync

from posthog.clickhouse.client.connection import ClickHouseUser
from posthog.dataclasses import frozen

from products.signals.backend.github_recovery import GITHUB_RECOVERY_WINDOW
from products.signals.backend.models import SignalReport, SignalScoutRun, SignalSpend
from products.signals.backend.pricing import cost_to_spend
from products.signals.backend.spend_billing import (
    apply_report_billing,
    scout_spend_exempt,
    trial_spend_exempt,
    uses_spend_billing,
)
from products.signals.backend.trial.funding import TrialFunding

logger = structlog.get_logger(__name__)

EXPIRED_RECOVERY_SETTLEMENT_LOOKBACK = timedelta(days=7)
EXPIRED_RECOVERY_SETTLEMENT_BATCH = 100


@frozen
class SignalSpendSummary:
    total_spend: float
    failed_stages: list[str]


def signal_id_for(*, team_id: int, source_product: str, source_type: str, idempotency_key: str | None = None) -> str:
    return (
        str(uuid5(NAMESPACE_URL, f"signals:{team_id}:{source_product}:{source_type}:{idempotency_key}"))
        if idempotency_key
        else str(uuid4())
    )


def finalized_signal_ids(*, team_id: int, signal_ids: Sequence[str]) -> set[str]:
    if not signal_ids:
        return set()
    return {
        str(signal_id)
        for signal_id in SignalSpend.objects.for_team(team_id)
        .filter(kind=SignalSpend.Kind.AD_HOC, signal_id__in=signal_ids, finalized_at__isnull=False)
        .values_list("signal_id", flat=True)
    }


def report_triggering_signal(
    *, team_id: int, report_id: str, ch_user: ClickHouseUser = ClickHouseUser.DEFAULT
) -> str | None:
    report = SignalReport.objects.filter(team_id=team_id, id=report_id).only("triggering_signal_id", "team_id").first()
    if report is None:
        return None
    if report.triggering_signal_id is not None:
        return str(report.triggering_signal_id)

    from products.signals.backend.signal_metadata import (
        fetch_signals_for_report_sync,  # noqa: PLC0415 — keeps HogQL off Django startup
    )

    signals = fetch_signals_for_report_sync(report.team, report_id, newest=1, ch_user=ch_user)
    if not signals or finalized_signal_ids(team_id=team_id, signal_ids=[signals[0]["signal_id"]]):
        return None
    with transaction.atomic():
        reports = SignalReport.objects.filter(team_id=team_id, id=report_id)
        reports.filter(triggering_signal_id__isnull=True).update(triggering_signal_id=signals[0]["signal_id"])
        signal_id = reports.values_list("triggering_signal_id", flat=True).get()
    return str(signal_id)


@frozen
class SignalMetadataChange:
    report_id: str | None = None
    deleted: bool = False
    clear_content: bool = False
    expected_report_id: str | None = None


@frozen
class SignalSpendUpdate:
    team_id: int
    signal_id: str
    changes: list[SignalMetadataChange] = field(default_factory=list)


@frozen
class SignalSpendPublication:
    signal: SignalSpendUpdate
    summary: SignalSpendSummary
    versions: dict[str, int]


async def submit_signal_metadata_updates(
    *,
    team_id: int,
    signal_ids: list[str],
    change: SignalMetadataChange | None = None,
) -> None:
    from temporalio.common import WorkflowIDReusePolicy  # noqa: PLC0415 — keeps Temporal off Django startup

    from posthog.temporal.common.client import async_connect  # noqa: PLC0415 — keeps Temporal off Django startup

    if not signal_ids:
        return
    client = await asyncio.wait_for(async_connect(), timeout=5)
    for start in range(0, len(signal_ids), 20):
        await asyncio.gather(
            *(
                client.start_workflow(
                    "update-signal-spend",
                    SignalSpendUpdate(team_id=team_id, signal_id=signal_id),
                    id=f"signal-spend-{team_id}-{signal_id}",
                    task_queue=settings.VIDEO_EXPORT_TASK_QUEUE,
                    id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
                    start_signal="update_metadata" if change else "refresh",
                    start_signal_args=[change] if change else [],
                    rpc_timeout=timedelta(seconds=5),
                )
                for signal_id in signal_ids[start : start + 20]
            )
        )


def lock_signal_spend(*, team_id: int, signal_id: str) -> None:
    # Report admission must serialize with settlement even before the spend row exists.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"signals-spend:{team_id}:{UUID(signal_id)}"]
        )


def _locked_ad_hoc_spend(
    *, team_id: int, signal_id: str, trial_grant_id: str | None = None, billing_exempt: bool = False
) -> SignalSpend:
    lock_signal_spend(team_id=team_id, signal_id=signal_id)
    spend, _ = SignalSpend.objects.for_team(team_id).get_or_create(
        team_id=team_id,
        signal_id=signal_id,
        kind=SignalSpend.Kind.AD_HOC,
        # get_or_create calls callable defaults only when it creates the row, so the trial lookup is
        # skipped for existing rows. django-stubs types defaults as plain field values.
        defaults={
            "billing_exempt": lambda: billing_exempt or bool(trial_grant_id) or trial_spend_exempt(team_id),
            "trial_grant_id": trial_grant_id,
            "usage_billing": lambda: uses_spend_billing(team_id),
        },  # type: ignore[misc]
    )
    return SignalSpend.objects.for_team(team_id).select_for_update().get(id=spend.id)


def begin_signal_spend(
    *, team_id: int, signal_id: str, billing_exempt: bool = False, trial_grant_id: str | None = None
) -> None:
    with transaction.atomic():
        _locked_ad_hoc_spend(
            team_id=team_id,
            signal_id=signal_id,
            billing_exempt=billing_exempt,
            trial_grant_id=trial_grant_id,
        )


def _save_ad_hoc_spend(spend: SignalSpend, *, finalize: bool = False) -> None:
    if spend.finalized_at is not None:
        return
    spend.accounting_failed = bool(spend.llm_failed_stages)
    spend.accounting_pending = bool(spend.pending_requests)
    if finalize:
        spend.finalization_requested_at = spend.finalization_requested_at or timezone.now()
    if spend.finalization_requested_at and not (spend.accounting_failed or spend.accounting_pending):
        spend.finalized_at = timezone.now()
    spend.save()


def record_llm_spend(
    request_id: str | None = None,
    *,
    token_cost_microusd: int | None,
    team_id: int | None,
    stage: str,
    signal_id: str | None = None,
    source_id: str | None = None,
    trial_grant_id: str | None = None,
    strict: bool = False,
    finalize: bool = False,
) -> None:
    if team_id is None or signal_id is None:
        return
    if strict and token_cost_microusd is not None:
        raise ValueError("Register the request before settling its cost")
    with transaction.atomic():
        spend = _locked_ad_hoc_spend(team_id=team_id, signal_id=signal_id, trial_grant_id=trial_grant_id)
        if spend.finalized_at is not None:
            if strict:
                raise ValueError("Cannot add generation costs to finalized spend")
            # Settlement runs after the model call, so raising would discard a paid response and fail every retry.
            if not source_id:
                logger.warning(
                    "signals.spend.finalized_generation_skipped", team_id=team_id, signal_id=signal_id, stage=stage
                )
            return
        if trial_grant_id:
            if str(spend.trial_grant_id) != trial_grant_id:
                raise ValueError("Generation funding cannot change")
        if source_id:
            pending = dict(spend.pending_requests)
            if strict:
                pending.setdefault(source_id, {"stage": stage, "request_id": request_id})
            elif source_id not in pending:
                return
            if token_cost_microusd is not None:
                spend.spend += cost_to_spend(token_cost_microusd)
                pending.pop(source_id, None)
            elif request_id:
                pending[source_id]["request_id"] = request_id
            spend.pending_requests = pending
        elif token_cost_microusd is None:
            spend.llm_failed_stages = sorted(set(spend.llm_failed_stages) | {stage})
        else:
            spend.spend += cost_to_spend(token_cost_microusd)
        _save_ad_hoc_spend(spend, finalize=finalize)


def signal_spend_summaries(*, team_id: int, signal_ids: list[str]) -> dict[str, SignalSpendSummary]:
    ids = []
    for signal_id in dict.fromkeys(signal_ids):
        try:
            ids.append(UUID(signal_id))
        except ValueError:
            continue
    amounts: dict[str, Decimal] = {}
    failures: dict[str, set[str]] = {}
    for spend in (
        SignalSpend.objects.for_team(team_id)
        .filter(signal_id__in=ids)
        .only("signal_id", "kind", "spend", "accounting_failed", "llm_failed_stages")
    ):
        if spend.kind is None:
            continue
        key = str(spend.signal_id)
        amounts[key] = amounts.get(key, Decimal(0)) + spend.spend
        if spend.accounting_failed:
            failures.setdefault(key, set()).update(spend.llm_failed_stages or [spend.kind])
    return {
        key: SignalSpendSummary(total_spend=float(amount), failed_stages=sorted(failures.get(key, set())))
        for key, amount in amounts.items()
    }


def signal_spend_totals(*, team_id: int, signal_ids: list[str]) -> dict[str, float]:
    return {
        key: value.total_spend for key, value in signal_spend_summaries(team_id=team_id, signal_ids=signal_ids).items()
    }


def _save_scout_total(spend: SignalSpend) -> None:
    if spend.scout_run_id is not None:
        SignalScoutRun.objects.for_team(spend.team_id).filter(id=spend.scout_run_id).update(
            total_spend=spend.spend,
            metadata=Func(
                Coalesce(F("metadata"), Value({}, output_field=JSONField())),
                Value("{spend_accounting_failed_stages}"),
                Value(["scout"] if spend.accounting_failed else [], output_field=JSONField()),
                function="jsonb_set",
                output_field=JSONField(),
            ),
        )


def record_task_spend(
    *,
    team_id: int,
    run_id: str,
    stage: str,
    signal_id: str | None = None,
    scout_run_id: str | None = None,
    report_id: str | None = None,
    implementation_kind: str | None = None,
) -> None:
    from products.tasks.backend.facade.billing import locked_task_run_spend  # noqa: PLC0415

    if scout_run_id:
        kind = SignalSpend.Kind.SCOUT_RUN
        signal_id, report_id = None, None
    elif stage == "custom_agent":
        kind = SignalSpend.Kind.CUSTOM_AGENT
        signal_id, report_id = None, None
    elif stage == "implementation":
        kind = SignalSpend.Kind(implementation_kind or SignalSpend.Kind.REVIEWER_TRIGGERED_IMPLEMENTATION)
        if kind not in {
            SignalSpend.Kind.REVIEWER_TRIGGERED_IMPLEMENTATION,
            SignalSpend.Kind.SCOUT_TRIGGERED_IMPLEMENTATION,
        }:
            raise ValueError("Implementation requires an implementation spend kind")
        if report_id is None:
            raise ValueError("Implementation spend requires its report")
        signal_id = None
    elif stage in {SignalSpend.Kind.RESEARCH, SignalSpend.Kind.REPO_SELECTION}:
        kind = SignalSpend.Kind(stage)
        if signal_id is None:
            raise ValueError("Research and repository selection require their triggering signal")
    else:
        return
    report = SignalReport.objects.filter(team_id=team_id, id=report_id).first() if report_id else None
    owner_report_id = report_id if stage == "implementation" and scout_run_id is None else None
    with locked_task_run_spend(team_id=team_id, run_id=UUID(run_id)) as run:
        spend, created = SignalSpend.objects.for_team(team_id).get_or_create(
            team_id=team_id,
            task_run_id=run.run_id,
            defaults={"kind": kind, "signal_id": signal_id, "scout_run_id": scout_run_id, "report_id": owner_report_id},
        )
        spend = SignalSpend.objects.for_team(team_id).select_for_update().get(id=spend.id)
        if (str(spend.signal_id), str(spend.scout_run_id), str(spend.report_id)) != (
            str(signal_id),
            str(scout_run_id),
            str(owner_report_id),
        ):
            raise ValueError("Task run is already owned by another spend owner")
        if spend.finalized_at is not None:
            return
        if run.trial_grant_id:
            if spend.trial_grant_id and str(spend.trial_grant_id) != run.trial_grant_id:
                raise ValueError("Task funding cannot change")
            spend.trial_grant_id = UUID(run.trial_grant_id)
            spend.billing_exempt = True
        spend.billing_exempt = spend.billing_exempt or run.billing_exempt
        if created:
            spend.created_at = run.created_at
            spend.billing_exempt = spend.billing_exempt or trial_spend_exempt(team_id)
            if scout_run_id:
                scout = SignalScoutRun.objects.for_team(team_id).get(id=scout_run_id)
                spend.created_at = min(spend.created_at, scout.created_at)
                spend.billing_exempt = spend.billing_exempt or scout_spend_exempt(scout)
            spend.usage_billing = uses_spend_billing(team_id, started_at=spend.created_at)
            if report:
                apply_report_billing(spend, report)
        spend.spend = cost_to_spend(
            run.standard_cost_microusd or 0, compute_cost_microusd=run.compute_cost_microusd, task_count=1
        )
        spend.accounting_failed = spend.accounting_failed or run.accounting_failed
        spend.accounting_pending = not run.complete
        spend.save()
        _save_scout_total(spend)


def record_task_cost_delta(
    *, team_id: int, run_id: UUID, cost_delta_microusd: int, accounting_failed: bool = False
) -> None:
    # The sender holds the run lock and commits this delta together with gateway request deduplication.
    with transaction.atomic():
        spend = SignalSpend.objects.for_team(team_id).select_for_update().filter(task_run_id=run_id).first()
        if spend is None or spend.finalized_at is not None:
            return
        spend.spend += cost_to_spend(cost_delta_microusd)
        spend.accounting_failed = spend.accounting_failed or accounting_failed
        spend.save()
        _save_scout_total(spend)


def register_report_task_spend(
    *,
    team_id: int,
    run_id: str,
    report_id: str | None,
    stage: str | None,
    signal_id: str | None = None,
    implementation_kind: str | None = None,
) -> None:
    if stage not in {"research", "implementation", "repo_selection", "custom_agent"}:
        return
    if SignalSpend.objects.for_team(team_id).filter(task_run_id=run_id).exists():
        return
    if stage not in {"implementation", "custom_agent"} and signal_id is None and report_id is not None:
        signal_id = report_triggering_signal(team_id=team_id, report_id=report_id)
    record_task_spend(
        team_id=team_id,
        run_id=run_id,
        report_id=report_id,
        signal_id=signal_id,
        stage=stage,
        implementation_kind=implementation_kind,
    )


def complete_signal_pipeline(
    *, team_id: int, signal_id: str, report_id: str | None = None, billing_exempt: bool = False
) -> None:
    with transaction.atomic():
        spend = _locked_ad_hoc_spend(team_id=team_id, signal_id=signal_id)
        if spend.finalized_at is not None:
            return
        spend.billing_exempt = spend.billing_exempt or billing_exempt
        report = SignalReport.objects.filter(team_id=team_id, id=report_id).first() if report_id else None
        if report:
            apply_report_billing(spend, report)
        # The summary can still make one-shot calls after grouping hands off this signal.
        handed_off = (
            report
            and UUID(signal_id) in {report.triggering_signal_id, report.pending_triggering_signal_id}
            and report.status != SignalReport.Status.POTENTIAL
        )
        _save_ad_hoc_spend(spend, finalize=not handed_off)


def begin_report_spend(*, team_id: int, report_id: str, signal_id: str, billing_exempt: bool = False) -> None:
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().get(team_id=team_id, id=report_id)
        if (
            not billing_exempt
            and report.research_blocked_reason is not None
            and report.triggering_signal_id is not None
            and report.triggering_signal_id != UUID(signal_id)
        ):
            # A newer signal takes over research that GitHub suspended, so the owner kept open for
            # recovery is done.
            previous = _locked_ad_hoc_spend(team_id=team_id, signal_id=str(report.triggering_signal_id))
            if previous.finalized_at is None:
                apply_report_billing(previous, report)
                _save_ad_hoc_spend(previous, finalize=True)
            report.triggering_signal_id = UUID(signal_id)
            report.save(update_fields=["triggering_signal_id"])
        funding = TrialFunding.from_dict(report.self_driving_funding)
        spend = _locked_ad_hoc_spend(
            team_id=team_id,
            signal_id=signal_id,
            trial_grant_id=str(funding.grant_id) if funding and funding.grant_id else None,
        )
        if spend.finalized_at is not None:
            return
        spend.billing_exempt = spend.billing_exempt or billing_exempt
        apply_report_billing(spend, report)
        _save_ad_hoc_spend(spend)


def finish_report_spend(*, team_id: int, report_id: str, signal_id: str) -> None:
    with transaction.atomic():
        report = SignalReport.objects.select_for_update().filter(team_id=team_id, id=report_id).first()
        if (
            report
            and report.status == SignalReport.Status.CANDIDATE
            and report.research_blocked_reason is not None
            and report.triggering_signal_id == UUID(signal_id)
        ):
            # GitHub suspended this research. The recovery run needs an open owner to research
            # under, so the spend stays open until that run or a newer signal finishes it.
            return
        spend = _locked_ad_hoc_spend(team_id=team_id, signal_id=signal_id)
        # Lock both receipts before their shared grant; late settlement locks receipt then grant.
        pending = (
            _locked_ad_hoc_spend(team_id=team_id, signal_id=str(report.pending_triggering_signal_id))
            if report
            and report.triggering_signal_id == UUID(signal_id)
            and report.pending_triggering_signal_id not in {None, report.triggering_signal_id}
            else None
        )
        if spend.finalized_at is None:
            if report:
                apply_report_billing(spend, report)
            _save_ad_hoc_spend(spend, finalize=True)
        if report and pending is not None:
            if pending.finalized_at is None:
                apply_report_billing(pending, report)
                _save_ad_hoc_spend(pending, finalize=True)
            report.pending_triggering_signal_id = None
            report.save(update_fields=["pending_triggering_signal_id"])
        if report and report.status == SignalReport.Status.CANDIDATE and report.triggering_signal_id == UUID(signal_id):
            report.triggering_signal_id = None
            report.save(update_fields=["triggering_signal_id"])


def close_expired_recovery_spend() -> None:
    expired_before = timezone.now() - GITHUB_RECOVERY_WINDOW
    open_owner = SignalSpend.objects.unscoped().filter(
        team_id=OuterRef("team_id"),
        signal_id=OuterRef("triggering_signal_id"),
        kind=SignalSpend.Kind.AD_HOC,
        finalized_at__isnull=True,
    )
    owners = list(
        SignalReport.objects.filter(
            Exists(open_owner),
            status=SignalReport.Status.CANDIDATE,
            research_blocked_reason__isnull=False,
            research_blocked_at__lte=expired_before,
            research_blocked_at__gt=expired_before - EXPIRED_RECOVERY_SETTLEMENT_LOOKBACK,
        )
        .order_by("research_blocked_at")
        .values_list("team_id", "id", "triggering_signal_id")[:EXPIRED_RECOVERY_SETTLEMENT_BATCH]
    )
    for team_id, report_id, signal_id in owners:
        with transaction.atomic():
            report = (
                SignalReport.objects.select_for_update()
                .filter(
                    team_id=team_id,
                    id=report_id,
                    status=SignalReport.Status.CANDIDATE,
                    triggering_signal_id=signal_id,
                    research_blocked_at__lte=expired_before,
                )
                .first()
            )
            if report is None:
                continue
            spend = _locked_ad_hoc_spend(team_id=team_id, signal_id=str(signal_id))
            spend.billing_exempt = True
            spend.trial_grant_id = None
            _save_ad_hoc_spend(spend, finalize=True)


def complete_task_spend(
    *, team_id: int, run_id: str, report_id: str | None = None, final_attempt: bool = False
) -> None:
    from products.tasks.backend.facade.billing import (  # noqa: PLC0415
        TaskTokenUsageUnavailable,
        locked_task_run_spend,
        process_pending_gateway_usage,
    )

    spend = SignalSpend.objects.for_team(team_id).filter(task_run_id=UUID(str(run_id))).first()
    if spend is None:
        return
    if spend.finalized_at is None and not spend.accounting_failed:
        with locked_task_run_spend(team_id=team_id, run_id=UUID(run_id)) as run:
            if not run.is_terminal:
                return
        try:
            if not run.accounting_failed:
                process_pending_gateway_usage(run_id=UUID(run_id), team_id=team_id, limit=1000)
        except Exception:
            if not final_attempt:
                raise
        with locked_task_run_spend(team_id=team_id, run_id=UUID(run_id)) as run:
            spend = SignalSpend.objects.for_team(team_id).select_for_update().get(id=spend.id)
            if spend.finalized_at is None and not spend.accounting_failed:
                billing_report_id = spend.report_id or report_id
                if billing_report_id is not None:
                    report = (
                        SignalReport.objects.filter(team_id=team_id, id=billing_report_id)
                        .only("billing_exempt_reason")
                        .first()
                    )
                    if report:
                        apply_report_billing(spend, report)
                spend.spend = cost_to_spend(
                    run.standard_cost_microusd or 0, compute_cost_microusd=run.compute_cost_microusd, task_count=1
                )
                # The shared sweep settles late costs after this worker exhausts its retries.
                spend.accounting_failed = run.accounting_failed
                spend.accounting_pending = not run.complete
                if run.is_terminal and run.complete:
                    spend.finalized_at = timezone.now()
                spend.save()
                _save_scout_total(spend)
        if spend.finalized_at is None and not spend.accounting_failed and not final_attempt:
            raise TaskTokenUsageUnavailable("Task usage is not settled yet")
    if spend.signal_id:
        async_to_sync(submit_signal_metadata_updates)(team_id=team_id, signal_ids=[str(spend.signal_id)])


def refresh_task_spend(*, team_id: int, run_id: str, strict: bool = False) -> str | None:
    from products.tasks.backend.facade.billing import locked_task_run_spend  # noqa: PLC0415

    with locked_task_run_spend(team_id=team_id, run_id=UUID(run_id)) as run:
        spend = SignalSpend.objects.for_team(team_id).select_for_update().filter(task_run_id=run.run_id).first()
        if spend is None:
            if strict:
                raise ValueError("Task spend must be registered before trial execution")
            return None
        if spend.finalized_at is None:
            spend.spend = cost_to_spend(
                run.standard_cost_microusd or 0, compute_cost_microusd=run.compute_cost_microusd, task_count=1
            )
            spend.accounting_failed = spend.accounting_failed or run.accounting_failed
            spend.accounting_pending = not run.complete
            spend.save()
            _save_scout_total(spend)
        return str(spend.id)
