import { useActions, useValues } from 'kea'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { ACCOUNT_ENGINE_OPTIONS, accountDashboardLogic } from './accountDashboardLogic'
import { QuillAccountEngineToggle } from './QuillAccountEngineToggle'

export function AccountEngineToggle(): JSX.Element {
    const { engine } = useValues(accountDashboardLogic)
    const { setEngine } = useActions(accountDashboardLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillAccountEngineToggle />
    }

    return (
        <LemonSegmentedButton
            size="small"
            value={engine}
            onChange={setEngine}
            data-attr="account-detail-engine-toggle"
            options={ACCOUNT_ENGINE_OPTIONS}
        />
    )
}
