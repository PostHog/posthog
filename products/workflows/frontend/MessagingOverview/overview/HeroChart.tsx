import clsx from 'clsx'
import { useActions } from 'kea'
import { useMemo } from 'react'

import { IconChevronRight, IconTrending, IconWarning } from '@posthog/icons'
import { Tooltip } from '@posthog/lemon-ui'
import { Series, TimeSeriesLineChart } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { getColorVar } from 'lib/colors'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingHighlightApi,
    MessagingOverviewApi,
    MessagingSeriesApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { messagingDrawerLogic, peekForMessage } from '../drawer/messagingDrawerLogic'
import { MessagingDelta } from '../MessagingDelta'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { attentionText, clickRate, openRate, sentCount } from '../messagingMetrics'

type SeriesKey = keyof Omit<MessagingSeriesApi, 'labels'>

const STAGES: { key: SeriesKey; label: string; colorVar: string }[] = [
    { key: 'sent', label: 'Sent', colorVar: 'color-slate-500' },
    { key: 'delivered', label: 'Delivered', colorVar: 'color-blue-500' },
    { key: 'opened', label: 'Opened', colorVar: 'color-violet-500' },
    { key: 'clicked', label: 'Clicked', colorVar: 'color-amber-500' },
    { key: 'workflow_conversions', label: 'Conversions', colorVar: 'color-emerald-500' },
]

function stageTotal(overview: MessagingOverviewApi, key: SeriesKey): number {
    const { totals } = overview
    switch (key) {
        case 'sent':
            return sentCount(totals)
        case 'delivered':
            return totals.email_delivered
        case 'opened':
            return totals.email_opened + totals.push_opened
        case 'clicked':
            return totals.email_clicked
        default:
            return totals.workflow_conversions
    }
}

function Callout({
    tone,
    label,
    name,
    value,
    detail,
    kind,
    onClick,
    dataAttr,
}: {
    tone: 'warning' | 'success' | 'muted'
    label: string
    name: string
    value?: string
    detail: string
    kind?: MessagingHighlightApi['kind']
    onClick?: () => void
    dataAttr: string
}): JSX.Element {
    return (
        <button
            type="button"
            onClick={onClick}
            disabled={!onClick}
            className={clsx(
                'group/callout flex min-w-0 flex-1 items-center gap-2.5 rounded-md border px-3 py-2 text-left transition-colors',
                onClick ? 'cursor-pointer hover:bg-fill-button-tertiary-hover' : 'cursor-default',
                tone === 'warning' && 'border-warning bg-warning-highlight'
            )}
            data-attr={dataAttr}
        >
            <span
                className={clsx(
                    'flex size-7 shrink-0 items-center justify-center rounded-full text-base',
                    tone === 'warning' && 'text-warning',
                    tone === 'success' && 'text-success',
                    tone === 'muted' && 'bg-surface-secondary text-tertiary'
                )}
            >
                {tone === 'warning' ? <IconWarning /> : <IconTrending />}
            </span>
            <span className="flex min-w-0 flex-1 flex-col leading-tight">
                <span className="text-xs font-medium text-tertiary">{label}</span>
                <span className="flex min-w-0 items-center gap-1.5">
                    {kind && <MessagingKindIcon kind={kind} size="small" />}
                    <span className="ph-no-capture truncate text-sm font-semibold" title={name}>
                        {name}
                    </span>
                </span>
                <span className="truncate text-xs text-secondary">{detail}</span>
            </span>
            {value && <span className="shrink-0 text-right text-base font-semibold tabular-nums">{value}</span>}
            {onClick && (
                <IconChevronRight className="shrink-0 text-tertiary transition-transform group-hover/callout:translate-x-0.5 motion-reduce:transition-none" />
            )}
        </button>
    )
}

function topPerformer(
    overview: MessagingOverviewApi
): { highlight: MessagingHighlightApi; value: string; detail: string } | null {
    const { top_conversions, top_click_rate, top_volume } = overview.highlights
    if (top_conversions && top_conversions.value > 0) {
        return {
            highlight: top_conversions,
            value: humanFriendlyNumber(top_conversions.value),
            detail: 'Most conversions in this range',
        }
    }
    if (top_click_rate) {
        return {
            highlight: top_click_rate,
            value: percentage(top_click_rate.value, 1),
            detail: 'Best click rate on tracked emails',
        }
    }
    if (top_volume) {
        return {
            highlight: top_volume,
            value: humanFriendlyNumber(top_volume.value),
            detail: 'Most sent in this range',
        }
    }
    return null
}

function Callouts({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { openPeek } = useActions(messagingDrawerLogic)
    const attention = overview.attention[0] ?? null
    const attentionCount = overview.tab_counts.needs_attention ?? overview.attention.length
    const top = topPerformer(overview)
    const openHighlight = (highlight: MessagingHighlightApi): void => {
        const message = [...overview.messages, ...overview.attention].find(
            (candidate) => candidate.workflow_id === highlight.workflow_id
        )
        openPeek(
            peekForMessage(
                message ?? {
                    kind: highlight.kind,
                    workflow_id: highlight.workflow_id,
                    is_code_send: false,
                    code_email_id: null,
                    template_id: null,
                }
            ),
            highlight.name
        )
    }

    return (
        <div className="flex flex-col gap-2 @min-[48rem]/main-content:flex-row" data-attr="messaging-hub-callouts">
            {attention ? (
                <Callout
                    tone="warning"
                    label={attentionCount > 1 ? `Needs attention, 1 of ${attentionCount}` : 'Needs attention'}
                    name={attention.name}
                    kind={attention.kind}
                    detail={attentionText(attention.attention_reasons) || 'Check this message.'}
                    onClick={() => openPeek(peekForMessage(attention), attention.name)}
                    dataAttr="messaging-hub-callout-attention"
                />
            ) : (
                <Callout
                    tone="muted"
                    label="Needs attention"
                    name="Nothing to fix"
                    detail="No message needs attention in this range."
                    dataAttr="messaging-hub-callout-attention"
                />
            )}
            {top && (
                <Callout
                    tone="success"
                    label="Top performer"
                    name={top.highlight.name}
                    kind={top.highlight.kind}
                    value={top.value}
                    detail={top.detail}
                    onClick={() => openHighlight(top.highlight)}
                    dataAttr="messaging-hub-callout-top"
                />
            )}
        </div>
    )
}

export function HeroChart({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const theme = useChartTheme()
    const series = useMemo(
        (): Series[] =>
            STAGES.map((stage) => ({
                key: stage.key,
                label: stage.label,
                data: overview.series[stage.key],
                color: getColorVar(stage.colorVar),
                ...(stage.key === 'sent' ? { fill: { gradient: true } } : {}),
            })),
        [overview.series]
    )
    const opens = openRate(overview.totals)
    const clicks = clickRate(overview.totals)

    return (
        <section
            className="flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4"
            data-attr="messaging-hub-hero"
        >
            <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
                <div>
                    <h3 className="m-0 text-sm font-semibold">Sent to converted</h3>
                    <Tooltip title="Each stage counts its own events in this range, so a later stage is not a share of the one before. Counts are events, not unique recipients.">
                        <p className="m-0 cursor-help text-xs text-secondary underline decoration-dotted">
                            Totals for this range
                        </p>
                    </Tooltip>
                </div>
                <div className="ml-auto flex flex-wrap gap-5 text-right">
                    <div>
                        <div className="text-xs text-tertiary">Sent</div>
                        <div className="flex items-baseline justify-end gap-1.5">
                            <span className="text-base font-semibold tabular-nums">
                                {humanFriendlyNumber(sentCount(overview.totals))}
                            </span>
                            <MessagingDelta
                                deltaPct={overview.previous_totals === null ? null : overview.sent_delta_pct}
                            />
                        </div>
                    </div>
                    <div>
                        <Tooltip title="Opens divided by emails sent with open tracking on, plus push sends.">
                            <span className="cursor-help text-xs text-tertiary underline decoration-dotted">
                                Open rate
                            </span>
                        </Tooltip>
                        <div className="text-base font-semibold tabular-nums">
                            {opens === null ? '-' : percentage(opens, 1)}
                        </div>
                    </div>
                    <div>
                        <Tooltip title="Email clicks divided by emails sent with tracking on. Repeat clicks count, so it can pass 100%.">
                            <span className="cursor-help text-xs text-tertiary underline decoration-dotted">
                                Click rate
                            </span>
                        </Tooltip>
                        <div className="text-base font-semibold tabular-nums">
                            {clicks === null ? '-' : percentage(clicks, 1)}
                        </div>
                    </div>
                </div>
            </div>
            <dl className="m-0 grid grid-cols-5 gap-2" data-attr="messaging-hub-hero-stages">
                {STAGES.map((stage) => (
                    <div key={stage.key} className="flex min-w-0 flex-col">
                        <dt className="flex items-center gap-1 truncate text-xs text-secondary">
                            <span
                                className="size-2 shrink-0 rounded-full"
                                style={{ backgroundColor: getColorVar(stage.colorVar) }}
                            />
                            {stage.label}
                        </dt>
                        <dd className="m-0 text-sm font-semibold tabular-nums">
                            {humanFriendlyNumber(stageTotal(overview, stage.key))}
                        </dd>
                    </div>
                ))}
            </dl>
            <div className="flex h-56 flex-col">
                <TimeSeriesLineChart
                    series={series}
                    labels={overview.series.labels}
                    theme={theme}
                    config={{
                        xAxis: { timezone: 'UTC', interval: overview.interval },
                        yAxis: { format: 'short' },
                        legend: { show: false },
                    }}
                />
            </div>
            <Callouts overview={overview} />
        </section>
    )
}
