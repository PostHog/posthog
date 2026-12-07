import { useActions } from 'kea'

import { IconPulse } from '@posthog/icons'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SceneMenuBarItem } from '~/layout/scenes/components/SceneMenuBar'
import { SidePanelTab } from '~/types'

export function SceneMenuBarMetalyticsItem({ dataAttrKey }: { dataAttrKey: string }): JSX.Element {
    const { openSidePanel } = useActions(sidePanelStateLogic)
    return (
        <SceneMenuBarItem
            opensFloatingUi
            onClick={() => openSidePanel(SidePanelTab.Activity, 'metalytics')}
            data-attr={`${dataAttrKey}-menubar-metalytics`}
        >
            <IconPulse />
            View metalytics
        </SceneMenuBarItem>
    )
}
