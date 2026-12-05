import { Link, Tooltip } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { urls } from 'scenes/urls'

import { creditsToUsd, formatCredits, usdToCredits } from '../../utils/credits'

export function RecordedSpend({
    amount,
    description,
    linkToBreakdown = true,
}: {
    amount: number | null | undefined
    description?: string
    linkToBreakdown?: boolean
}): JSX.Element | null {
    const enabled = useFeatureFlag('SELF_DRIVING_USAGE_DISPLAY')
    if (!enabled) {
        return null
    }
    const explanation = [
        amount == null ? null : `About ${creditsToUsd(amount)} (${formatCredits(usdToCredits(1))} = $1).`,
        description,
        amount == null
            ? 'Usage was not recorded for this activity.'
            : 'Recorded AI credit usage, before free allowances and billing exemptions.',
    ]
        .filter(Boolean)
        .join(' ')
    return (
        <Tooltip
            title={
                <>
                    {explanation}
                    {linkToBreakdown && (
                        <p className="mb-0 mt-1">
                            <Link
                                to={urls.settings('environment-self-driving', 'self-driving-usage')}
                                className="text-xs"
                                // React bubbles a click out of the tooltip portal to the row link around the label.
                                onClick={(e) => e.stopPropagation()}
                                data-attr="self-driving-usage-breakdown-link"
                            >
                                View usage breakdown
                            </Link>
                        </p>
                    )}
                </>
            }
            interactive={linkToBreakdown}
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
