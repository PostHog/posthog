import { useActions, useValues } from 'kea'

import { LemonBadge, LemonTabs } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import type { SceneTabKey } from '../../types'
import { QuillScenesTabs } from './QuillScenesTabs'
import { type SceneTabConfig, scenesTabsLogic } from './scenesTabsLogic'

export function ScenesTabs(): JSX.Element {
    const { tabs, activeTab } = useValues(scenesTabsLogic)
    const { setTab } = useActions(scenesTabsLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillScenesTabs />
    }

    return (
        <>
            <LemonTabs
                activeKey={activeTab}
                tabs={tabs.map((tab: SceneTabConfig) => ({
                    key: tab.key,
                    label: tab.count ? (
                        <span className="flex items-center gap-1.5">
                            <span>{tab.label}</span>
                            <LemonBadge.Number count={tab.count} size="small" status="primary" maxDigits={3} />
                        </span>
                    ) : (
                        tab.label
                    ),
                }))}
                onChange={(key) => setTab(key as SceneTabKey)}
                sceneInset
            />
        </>
    )
}
