// PROTOTYPE (throwaway): a tiny trend line.
export function Sparkline({
    values,
    color = 'var(--data-color-1)',
    height = 36,
    highlightFrom,
}: {
    values: number[]
    color?: string
    height?: number
    /** Index from which the line is drawn as an anomaly. */
    highlightFrom?: number
}): JSX.Element {
    const max = Math.max(...values, 0.0001)
    const W = 200
    const pts = values.map((v, i) => [
        values.length <= 1 ? W / 2 : (i / (values.length - 1)) * W,
        height - (v / max) * (height - 4) - 2,
    ])
    const toPath = (points: number[][]): string => points.map((p, i) => `${i ? 'L' : 'M'}${p[0]},${p[1]}`).join(' ')
    return (
        <svg
            viewBox={`0 0 ${W} ${height}`}
            preserveAspectRatio="none"
            className="w-full"
            style={{ height }}
            aria-hidden
        >
            <path d={`${toPath(pts)} L${W},${height} L0,${height} Z`} fill={color} fillOpacity={0.12} />
            <path d={toPath(pts)} fill="none" stroke={color} strokeWidth={1.5} vectorEffect="non-scaling-stroke" />
            {highlightFrom !== undefined && highlightFrom < pts.length && (
                <path
                    d={toPath(pts.slice(Math.max(0, highlightFrom - 1)))}
                    fill="none"
                    stroke="var(--color-danger, #f14f58)"
                    strokeWidth={2}
                    vectorEffect="non-scaling-stroke"
                />
            )}
        </svg>
    )
}
