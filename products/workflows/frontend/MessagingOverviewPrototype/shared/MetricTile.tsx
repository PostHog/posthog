// PROTOTYPE (throwaway): a number with a one-sentence explanation of what it measures.
export function MetricTile({
    label,
    value,
    help,
    extra,
    tone,
}: {
    label: string
    value: string
    help: string
    extra?: React.ReactNode
    tone?: 'danger' | 'success'
}): JSX.Element {
    return (
        <div className="flex min-w-0 flex-col gap-0.5 rounded-lg bg-surface-secondary p-3">
            <div className="text-xs text-secondary">{label}</div>
            <div className="flex items-baseline gap-2">
                <span
                    className={`text-xl font-semibold tabular-nums ${tone === 'danger' ? 'text-danger' : tone === 'success' ? 'text-success' : ''}`}
                >
                    {value}
                </span>
                {extra}
            </div>
            <div className="text-[11px] leading-snug text-tertiary">{help}</div>
        </div>
    )
}
