// PROTOTYPE (throwaway): a layered funnel-over-time chart. Each step is an area drawn in front of the one
// before it, so the gap between two layers is the people lost at that step.
import { useMemo, useState } from 'react'

import { FunnelPoint, formatNumber } from '../prototypeData'

export const FUNNEL_LAYERS = [
    { key: 'sent', label: 'Sent', color: 'var(--data-color-10)', help: 'Messages that left PostHog.' },
    {
        key: 'delivered',
        label: 'Delivered',
        color: 'var(--data-color-1)',
        help: 'Accepted by the inbox provider, or by Apple or Google for push.',
    },
    {
        key: 'opened',
        label: 'Opened',
        color: 'var(--data-color-2)',
        help: 'Emails opened, plus push notifications tapped.',
    },
    {
        key: 'clicked',
        label: 'Clicked',
        color: 'var(--data-color-11)',
        help: 'People who clicked a link in the email or tapped the push.',
    },
    {
        key: 'converted',
        label: 'Converted',
        color: 'var(--data-color-7)',
        help: 'People who did your goal event within 7 days of clicking.',
    },
] as const

type LayerKey = (typeof FUNNEL_LAYERS)[number]['key']

const W = 1000

export function FunnelChart({
    series,
    height = 180,
    showLegend = true,
    muted = false,
}: {
    series: FunnelPoint[]
    height?: number
    showLegend?: boolean
    muted?: boolean
}): JSX.Element {
    const [hover, setHover] = useState<number | null>(null)
    const [hidden, setHidden] = useState<Set<LayerKey>>(new Set())

    const max = Math.max(1, ...series.map((p) => p.sent))
    // A square-root scale keeps clicks and conversions visible next to sends that are 50 times larger.
    const y = (value: number): number => height - (Math.sqrt(value) / Math.sqrt(max)) * (height - 6)
    const x = (index: number): number => (series.length <= 1 ? W / 2 : (index / (series.length - 1)) * W)

    const paths = useMemo(
        () =>
            FUNNEL_LAYERS.map((layer) => {
                const top = series.map((p, i) => `${x(i)},${y(p[layer.key])}`).join(' L')
                return {
                    ...layer,
                    area: `M0,${height} L${top} L${W},${height} Z`,
                    line: `M${top}`,
                }
            }),
        // eslint-disable-next-line react-hooks/exhaustive-deps
        [series, height, max]
    )

    const ticks = [max, max / 4, max / 16].map((v) => ({ value: v, top: y(v) }))
    const labelEvery = Math.ceil(series.length / 7)
    const point = hover !== null ? series[hover] : null

    return (
        <div className="flex flex-col gap-2">
            <div
                className="relative"
                style={{ height }}
                onMouseLeave={() => setHover(null)}
                onMouseMove={(event) => {
                    const rect = event.currentTarget.getBoundingClientRect()
                    const ratio = (event.clientX - rect.left) / rect.width
                    setHover(Math.max(0, Math.min(series.length - 1, Math.round(ratio * (series.length - 1)))))
                }}
                data-attr="messaging-funnel-chart"
            >
                {ticks.map((tick) => (
                    <div
                        key={tick.value}
                        className="pointer-events-none absolute inset-x-0 border-t border-dashed border-primary/60"
                        style={{ top: tick.top }}
                    >
                        <span className="absolute -top-2 left-0 bg-surface-primary pr-1 text-[10px] text-tertiary">
                            {formatNumber(tick.value)}
                        </span>
                    </div>
                ))}
                <svg
                    viewBox={`0 0 ${W} ${height}`}
                    preserveAspectRatio="none"
                    className={`absolute inset-0 size-full ${muted ? 'opacity-40 grayscale' : ''}`}
                    role="img"
                    aria-label="Sent, delivered, opened, clicked and converted over time"
                >
                    {paths
                        .filter((p) => !hidden.has(p.key))
                        .map((p) => (
                            <g key={p.key}>
                                <path d={p.area} fill={p.color} fillOpacity={0.28} />
                                <path
                                    d={p.line}
                                    fill="none"
                                    stroke={p.color}
                                    strokeWidth={1.75}
                                    vectorEffect="non-scaling-stroke"
                                />
                            </g>
                        ))}
                </svg>
                {series.map((p, i) =>
                    p.anomaly && !muted ? (
                        <div
                            key={`a-${i}`}
                            className="pointer-events-none absolute size-2.5 -translate-x-1/2 -translate-y-1/2 rounded-full border-2 border-[var(--color-bg-surface-primary)] bg-danger"
                            style={{ left: `${(x(i) / W) * 100}%`, top: y(p.sent) }}
                        />
                    ) : null
                )}
                {point && hover !== null && (
                    <>
                        <div
                            className="pointer-events-none absolute inset-y-0 w-px bg-[var(--color-text-secondary)]"
                            style={{ left: `${(x(hover) / W) * 100}%` }}
                        />
                        <div
                            className="pointer-events-none absolute top-1 z-10 min-w-44 rounded border bg-surface-primary p-2 text-xs shadow-md"
                            style={
                                x(hover) / W > 0.6
                                    ? { right: `${100 - (x(hover) / W) * 100 + 1}%` }
                                    : { left: `${(x(hover) / W) * 100 + 1}%` }
                            }
                        >
                            <div className="mb-1 font-semibold">{point.label}</div>
                            {FUNNEL_LAYERS.map((layer, index) => {
                                const value = point[layer.key]
                                const previous = index > 0 ? point[FUNNEL_LAYERS[index - 1].key] : 0
                                return (
                                    <div key={layer.key} className="flex items-center gap-2">
                                        <span className="size-2 rounded-sm" style={{ background: layer.color }} />
                                        <span className="flex-1">{layer.label}</span>
                                        <span className="font-semibold tabular-nums">{formatNumber(value)}</span>
                                        <span className="w-10 text-right text-tertiary tabular-nums">
                                            {index > 0 && previous ? `${Math.round((value / previous) * 100)}%` : ''}
                                        </span>
                                    </div>
                                )
                            })}
                            {point.anomaly && <div className="mt-1 text-danger">{point.anomaly}</div>}
                        </div>
                    </>
                )}
            </div>
            <div className="relative h-4 text-[10px] text-tertiary">
                {series.map((p, i) =>
                    i % labelEvery === 0 || i === series.length - 1 ? (
                        <span
                            key={i}
                            className="absolute -translate-x-1/2 whitespace-nowrap"
                            style={{ left: `${Math.min(96, Math.max(4, (x(i) / W) * 100))}%` }}
                        >
                            {p.label}
                        </span>
                    ) : null
                )}
            </div>
            {showLegend && (
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
                    {FUNNEL_LAYERS.map((layer) => (
                        <button
                            key={layer.key}
                            type="button"
                            title={layer.help}
                            className={`flex cursor-pointer items-center gap-1.5 ${hidden.has(layer.key) ? 'opacity-40' : ''}`}
                            onClick={() =>
                                setHidden((current) => {
                                    const next = new Set(current)
                                    next.has(layer.key) ? next.delete(layer.key) : next.add(layer.key)
                                    return next
                                })
                            }
                        >
                            <span className="size-2.5 rounded-sm" style={{ background: layer.color }} />
                            {layer.label}
                        </button>
                    ))}
                    <span className="flex items-center gap-1.5 text-tertiary">
                        <span className="size-2 rounded-full bg-danger" /> Anomaly
                    </span>
                    <span className="ml-auto text-tertiary">Square-root scale, so small steps stay visible</span>
                </div>
            )}
        </div>
    )
}
