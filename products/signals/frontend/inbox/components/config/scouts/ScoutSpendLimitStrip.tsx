import { useActions } from 'kea'

import { Link } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import type { SignalScoutConfigApi as SignalScoutConfig } from 'products/signals/frontend/generated/api.schemas'

import { scoutDetailActionsLogic } from '../../../logics/scoutDetailActionsLogic'
import { scoutSpendLimit, scoutSpendLimitUsageText } from '../../../utils/scoutSpendLimit'
import { ScoutSpendLimitResumeTime } from './ScoutSpendLimitResumeTime'
import { ScoutSpendLimitUsage } from './ScoutSpendLimitUsage'

/**
 * The scout page's spend against its limit, under the header. At the limit it also says when runs
 * can start again, which is the reason Run now gives on hover, readable without one.
 */
export function ScoutSpendLimitStrip({ config }: { config: SignalScoutConfig }): JSX.Element | null {
    const spendLimitEnabled = useFeatureFlag('SCOUTS_SPEND_LIMIT')
    const { openDialog } = useActions(scoutDetailActionsLogic({ skillName: config.skill_name }))
    const limit = scoutSpendLimit(config)
    if (!spendLimitEnabled || !limit) {
        return null
    }
    return (
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-secondary">
            <ScoutSpendLimitUsage limit={limit} text={`${scoutSpendLimitUsageText(limit)}.`} />
            <ScoutSpendLimitResumeTime limit={limit} />
            <Link className="text-xs" onClick={() => openDialog('settings')} data-attr="scout-spend-limit-change">
                Change limit
            </Link>
        </div>
    )
}
