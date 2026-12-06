// PROTOTYPE (throwaway): the Sent to converted chart with two compact callouts tucked under it. They replace the
// tall four-card spotlight strip: one message that needs attention and one top performer, each opening the message.
import clsx from 'clsx'
import { useMemo } from 'react'

import { IconArrowRight, IconChevronRight, IconTrending, IconWarning } from '@posthog/icons'
import { LemonButton, Tooltip } from '@posthog/lemon-ui'
import { Series, TimeSeriesLineChart } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { getColorVar } from 'lib/colors'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import type {
    MessagingHighlightApi,
    MessagingOverviewApi,
    MessagingSeriesApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { MessagingDelta } from '../MessagingDelta'
import { MessagingKindIcon } from '../MessagingKindIcon'
import { ATTENTION_REASON_LABELS, clickRate, sentCount } from '../messagingMetrics'
import { OpenTarget, targetForMessage, useOpenMessage } from './OpenMessage'

const LAYERS: { key: keyof Omit<MessagingSeriesApi, 'labels'>; label: string; colorVar: string }[] = [
    { key: 'sent', label: 'Sent', colorVar: 'color-slate-500' },
    { key: 'delivered', label: 'Delivered', colorVar: 'color-blue-500' },
    { key: 'opened', label: 'Opened', colorVar: 'color-violet-500' },
    { key: 'clicked', label: 'Clicked', colorVar: 'color-amber-500' },
    { key: 'workflow_conversions', label: 'Conversions', colorVar: 'color-emerald-500' },
]

function targetForHighlight(overview: MessagingOverviewApi, highlight: MessagingHighlightApi): OpenTarget {
    const message = overview.messages.find((candidate) => candidate.workflow_id === highlight.workflow_id)
    if (message) {
        return targetForMessage(message)
    }
    return targetForMessage({
        kind: highlight.kind,
        workflow_id: highlight.workflow_id,
        name: highlight.name,
        is_code_send: false,
        code_email_id: null,
        template_id: null,
    })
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
    value: string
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
                tone === 'warning' && 'border-warning/40 bg-warning-highlight',
                tone === 'success' && 'border-success/30'
            )}
            data-attr={dataAttr}
        >
            <span
                className={clsx(
                    'flex size-7 shrink-0 items-center justify-center rounded-full text-base',
                    tone === 'warning' && 'bg-warning/15 text-warning',
                    tone === 'success' && 'bg-success/15 text-success',
                    tone === 'muted' && 'bg-surface-secondary text-tertiary'
                )}
            >
                {tone === 'warning' ? <IconWarning /> : <IconTrending />}
            </span>
            <span className="flex min-w-0 flex-1 flex-col leading-tight">
                <span className="text-[11px] font-medium uppercase tracking-wide text-tertiary">{label}</span>
                <span className="flex min-w-0 items-center gap-1.5">
                    {kind && (
                        <span className="scale-[0.8]">
                            <MessagingKindIcon kind={kind} />
                        </span>
                    )}
                    <span className="truncate text-sm font-semibold" title={name}>
                        {name}
                    </span>
                </span>
                <span className="truncate text-xs text-secondary">{detail}</span>
            </span>
            <span className="shrink-0 text-right text-base font-semibold tabular-nums">{value}</span>
            {onClick && (
                <IconChevronRight className="shrink-0 text-tertiary transition-transform group-hover/callout:translate-x-0.5" />
            )}
        </button>
    )
}

export function Callouts({ overview }: { overview: MessagingOverviewApi }): JSX.Element {
    const { open } = useOpenMessage()
    const { highlights, tab_counts } = overview
    const attention = highlights.watch_out ?? overview.messages.find((message) => message.needs_attention) ?? null
    const attentionMessage = attention
        ? overview.messages.find((message) => message.workflow_id === attention.workflow_id)
        : undefined
    const top =
        highlights.top_conversions && highlights.top_conversions.value > 0
            ? {
                  highlight: highlights.top_conversions,
                  value: humanFriendlyNumber(highlights.top_conversions.value),
                  detail: 'Most conversions in this period',
              }
            : highlights.top_click_rate
              ? {
                    highlight: highlights.top_click_rate,
                    value: percentage(highlights.top_click_rate.value, 1),
                    detail: 'Highest click rate per send',
                }
              : highlights.top_volume
                ? {
                      highlight: highlights.top_volume,
                      value: humanFriendlyNumber(highlights.top_volume.value),
                      detail: 'Most sent in this period',
                  }
                : null

    return (
        <div className="flex flex-col gap-2 @min-[48rem]/main-content:flex-row" data-attr="prototype-callouts">
            {attention ? (
                <Callout
                    tone="warning"
                    label={`Needs attention${tab_counts.needs_attention > 1 ? ` · ${tab_counts.needs_attention} messages` : ''}`}
                    name={attention.name}
                    kind={attention.kind}
                    value={'value' in attention ? percentage(attention.value, 1) : ''}
                    detail={
                        attentionMessage?.attention_reasons.length
                            ? attentionMessage.attention_reasons.map((r) => ATTENTION_REASON_LABELS[r]).join(' ')
                            : 'Highest hard bounce or failure rate'
                    }
                    onClick={() =>
                        open(
                            attentionMessage
                                ? targetForMessage(attentionMessage)
                                : targetForHighlight(overview, attention as MessagingHighlightApi)
                        )
                    }
                    dataAttr="prototype-callout-attention"
                />
            ) : (
                <Callout
                    tone="muted"
                    label="Needs attention"
                    name="All clear"
                    value=""
                    detail="No message needs attention in this period"
                    dataAttr="prototype-callout-attention"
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
                    onClick={() => open(targetForHighlight(overview, top.highlight))}
                    dataAttr="prototype-callout-top"
                />
            )}
        </div>
    )
}

export function HeroChart({
    overview,
    onPerformance,
    height = 'h-64',
    className,
}: {
    overview: MessagingOverviewApi
    onPerformance?: () => void
    height?: string
    className?: string
}): JSX.Element {
    const theme = useChartTheme()
    const series = useMemo(
        (): Series[] =>
            LAYERS.map((layer) => ({
                key: layer.key,
                label: layer.label,
                data: overview.series[layer.key],
                color: getColorVar(layer.colorVar),
                ...(layer.key === 'sent' ? { fill: { gradient: true } } : {}),
            })),
        [overview.series]
    )
    const rate = clickRate(overview.totals)

    return (
        <section
            className={clsx('flex min-w-0 flex-col gap-3 rounded-lg border bg-surface-primary p-4', className)}
            data-attr="prototype-hero-chart"
        >
            <div className="flex flex-wrap items-start gap-x-6 gap-y-2">
                <div>
                    <h3 className="m-0 flex items-center gap-1 text-sm font-semibold">
                        {onPerformance ? (
                            <button
                                type="button"
                                className="group/perf flex cursor-pointer items-center gap-1"
                                onClick={onPerformance}
                                data-attr="prototype-performance"
                            >
                                <span className="group-hover/perf:underline">Sent to converted</span>
                                <IconArrowRight className="text-tertiary transition-transform group-hover/perf:translate-x-0.5" />
                            </button>
                        ) : (
                            'Sent to converted'
                        )}
                    </h3>
                    <p className="m-0 text-xs text-secondary">Counts are events, not unique recipients.</p>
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
                        <Tooltip title="Email clicks divided by deliveries. Repeat clicks count, so it can pass 100%.">
                            <span
                                tabIndex={0}
                                className="cursor-help text-xs text-tertiary underline decoration-dotted"
                            >
                                Click rate
                            </span>
                        </Tooltip>
                        <div className="text-base font-semibold tabular-nums">
                            {rate === null ? '-' : percentage(rate, 1)}
                        </div>
                    </div>
                    <div>
                        <div className="text-xs text-tertiary">Conversions</div>
                        <div className="text-base font-semibold tabular-nums">
                            {humanFriendlyNumber(overview.totals.workflow_conversions)}
                        </div>
                    </div>
                    {onPerformance && (
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            sideIcon={<IconArrowRight />}
                            onClick={onPerformance}
                            className="self-center"
                        >
                            Performance
                        </LemonButton>
                    )}
                </div>
            </div>
            <div className={clsx('flex flex-col', height)}>
                <TimeSeriesLineChart
                    series={series}
                    labels={overview.series.labels}
                    theme={theme}
                    config={{
                        xAxis: { timezone: 'UTC', interval: overview.interval },
                        yAxis: { format: 'short' },
                        legend: { show: true, position: 'bottom', interactive: true },
                    }}
                />
            </div>
            <Callouts overview={overview} />
        </section>
    )
}
