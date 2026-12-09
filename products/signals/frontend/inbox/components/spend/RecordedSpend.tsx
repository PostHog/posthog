import { Tooltip } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { creditsToUsd, formatCredits, usdToCredits } from '../../utils/credits'

export function RecordedSpend({
    amount,
    description,
}: {
    amount: number | null | undefined
    description?: string
}): JSX.Element | null {
    const enabled = useFeatureFlag('SELF_DRIVING_USAGE_DISPLAY')
    if (!enabled) {
        return null
    }
    return (
        <Tooltip
            title={[
                amount == null ? null : `About ${creditsToUsd(amount)} (${formatCredits(usdToCredits(1))} = $1).`,
                description,
                amount == null
                    ? 'Usage was not recorded for this activity.'
                    : 'Recorded AI credit usage, before free allowances and billing exemptions.',
            ]
                .filter(Boolean)
                .join(' ')}
            openOnClick
        >
            {/* The label sits inside row links (the scout roster card), so a tap that opens the tooltip must not also navigate. */}
            <span
                className="tabular-nums"
                translate="no"
                onClick={(e) => {
                    e.preventDefault()
                    e.stopPropagation()
                }}
            >
                {amount == null ? 'Not tracked' : formatCredits(amount)}
            </span>
        </Tooltip>
    )
}
