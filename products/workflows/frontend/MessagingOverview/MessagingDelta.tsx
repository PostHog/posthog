import clsx from 'clsx'

export function MessagingDelta({ deltaPct }: { deltaPct: number | null }): JSX.Element | null {
    if (deltaPct === null) {
        return null
    }
    const rounded = Math.round(deltaPct)
    return (
        <span
            className={clsx(
                'text-xs font-medium tabular-nums',
                rounded > 0 ? 'text-success' : rounded < 0 ? 'text-danger' : 'text-secondary'
            )}
            title="Change in sends against the period before"
        >
            {rounded > 0 ? `+${rounded}%` : `${rounded}%`}
        </span>
    )
}
