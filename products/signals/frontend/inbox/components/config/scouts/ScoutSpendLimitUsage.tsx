import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { cn } from 'lib/utils/css-classes'

import { type ScoutSpendLimit, scoutSpendLimitPercent } from '../../../utils/scoutSpendLimit'

/** A scout's spend against its limit: a small bar, full and in the warning color at the limit, beside the text. */
export function ScoutSpendLimitUsage({
    limit,
    text,
    className,
}: {
    limit: ScoutSpendLimit
    text: string
    className?: string
}): JSX.Element {
    return (
        <span className={cn('flex min-w-0 items-center gap-2', className)}>
            {/* LemonProgress fills its parent, so the parent sets the bar's width. */}
            <span className="flex w-16 shrink-0">
                <LemonProgress
                    percent={scoutSpendLimitPercent(limit)}
                    strokeColor={limit.reached ? 'var(--warning)' : undefined}
                    bgColor="var(--color-bg-fill-tertiary)"
                    aria-label="Spend limit used"
                />
            </span>
            <span className="min-w-0 tabular-nums">{text}</span>
        </span>
    )
}
