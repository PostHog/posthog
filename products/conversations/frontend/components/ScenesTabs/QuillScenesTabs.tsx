import { useActions, useValues } from 'kea'

import { Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import type { SceneTabKey } from '../../types'
import { scenesTabsLogic } from './scenesTabsLogic'

export function QuillScenesTabs(): JSX.Element {
    const { tabs, activeTab } = useValues(scenesTabsLogic)
    const { setTab } = useActions(scenesTabsLogic)

    return (
        // Bleeds to the scene's edges, as the Lemon tabs do, so the bottom border runs across the page.
        <Tabs
            value={activeTab}
            onValueChange={(key) => setTab(key as SceneTabKey)}
            className="-mx-4 -mt-3 border-b border-border px-4"
        >
            <TabsList variant="line">
                {tabs.map((tab) => (
                    <TabsTrigger key={tab.key} value={tab.key} data-attr={`support-scene-tab-${tab.key}`}>
                        <span>{tab.label}</span>
                        {tab.count ? <span className="text-xs text-secondary tabular-nums">{tab.count}</span> : null}
                    </TabsTrigger>
                ))}
            </TabsList>
        </Tabs>
    )
}
