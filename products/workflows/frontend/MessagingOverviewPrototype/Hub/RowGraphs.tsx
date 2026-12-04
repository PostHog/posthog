// PROTOTYPE (throwaway): the micro-charts inside a message row. Both follow the timeframe.
import { FunnelPoint, MessageStats, formatNumber } from '../prototypeData'
import { FUNNEL_LAYERS } from '../shared/FunnelChart'

/** Sends per bucket as thin bars. Buckets inside an anomaly turn red. */
export function SendBars({
    series,
    width = 96,
    height = 22,
}: {
    series: FunnelPoint[]
    width?: number
    height?: number
}): JSX.Element {
    const max = Math.max(1, ...series.map((p) => p.sent))
    const gap = series.length > 20 ? 1 : 2
    const barW = Math.max(1, (width - gap * (series.length - 1)) / series.length)
    return (
        <svg width={width} height={height} aria-hidden className="block">
            {series.map((p, i) => {
                const h = p.sent ? Math.max(1.5, (p.sent / max) * height) : 1
                return (
                    <rect
                        key={i}
                        x={i * (barW + gap)}
                        y={height - h}
                        width={barW}
                        height={h}
                        rx={0.75}
                        fill={p.anomaly ? '#ef4444' : p.sent ? '#64748b' : 'var(--color-border-primary, #ddd)'}
                    />
                )
            })}
        </svg>
    )
}

/** A rate per bucket as a line, with the anomaly part drawn red. */
export function RateLine({
    values,
    flagged,
    color,
    width = 96,
    height = 22,
}: {
    values: (number | null)[]
    flagged: boolean[]
    color: string
    width?: number
    height?: number
}): JSX.Element {
    const known = values.filter((v): v is number => v !== null)
    const max = Math.max(0.0001, ...known)
    const pts = values.map((v, i) => ({
        x: values.length <= 1 ? width / 2 : (i / (values.length - 1)) * width,
        y: v === null ? null : height - 2 - (v / max) * (height - 4),
        flagged: flagged[i],
    }))
    const segments: JSX.Element[] = []
    for (let i = 1; i < pts.length; i++) {
        const a = pts[i - 1]
        const b = pts[i]
        if (a.y === null || b.y === null) {
            continue
        }
        segments.push(
            <line
                key={i}
                x1={a.x}
                y1={a.y}
                x2={b.x}
                y2={b.y}
                stroke={b.flagged ? '#ef4444' : color}
                strokeWidth={b.flagged ? 2 : 1.5}
                strokeLinecap="round"
            />
        )
    }
    const last = [...pts].reverse().find((p) => p.y !== null)
    return (
        <svg width={width} height={height} aria-hidden className="block overflow-visible">
            {segments}
            {last && last.y !== null && (
                <circle cx={last.x} cy={last.y} r={2} fill={last.flagged ? '#ef4444' : color} />
            )}
        </svg>
    )
}

export function rateSeries(
    series: FunnelPoint[],
    top: 'sent' | 'delivered',
    bottom: keyof FunnelPoint
): (number | null)[] {
    return series.map((p) => (p[top] ? (p[bottom] as number) / p[top] : null))
}

/** Sent to converted as five shrinking bars, each labelled with its share of the step before. */
export function MiniFunnel({ stats }: { stats: MessageStats }): JSX.Element {
    const values = [stats.sent, stats.delivered, stats.opened, stats.clicked, stats.converted]
    const top = Math.max(1, values[0])
    return (
        <div className="flex items-end gap-1" title="Sent, delivered, opened, clicked, converted">
            {values.map((v, i) => (
                <div key={FUNNEL_LAYERS[i].key} className="flex w-9 flex-col items-center gap-0.5">
                    <div className="relative h-7 w-full overflow-hidden rounded-sm bg-surface-secondary">
                        <div
                            className="absolute inset-x-0 bottom-0 rounded-sm"
                            style={{
                                height: `${Math.max(4, Math.sqrt(v / top) * 100)}%`,
                                background: FUNNEL_LAYERS[i].color,
                            }}
                        />
                    </div>
                    <span className="text-[10px] leading-none tabular-nums text-secondary">
                        {i === 0 ? formatNumber(v) : values[i - 1] ? `${Math.round((v / values[i - 1]) * 100)}%` : '–'}
                    </span>
                </div>
            ))}
        </div>
    )
}

/** Sends as bars with the click rate drawn over them. */
export function ComboTrend({
    series,
    width = 132,
    height = 34,
}: {
    series: FunnelPoint[]
    width?: number
    height?: number
}): JSX.Element {
    return (
        <div className="relative" style={{ width, height }}>
            <div className="absolute inset-0 opacity-50">
                <SendBars series={series} width={width} height={height} />
            </div>
            <div className="absolute inset-0">
                <RateLine
                    values={rateSeries(series, 'delivered', 'clicked')}
                    flagged={series.map((p) => !!p.anomaly)}
                    color="#f59e0b"
                    width={width}
                    height={height}
                />
            </div>
        </div>
    )
}
