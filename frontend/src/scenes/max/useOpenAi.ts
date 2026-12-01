import { useValues } from 'kea'

import { openAiPrompt } from 'lib/utils/openAiPrompt'

import { sidePanelStateLogic } from '~/layout/navigation-3000/sidepanel/sidePanelStateLogic'
import { SidePanelTab } from '~/types'

import { MaxOpenContext, convertToMaxUIContext } from './utils'

export interface UseOpenAiReturn {
    /** Whether the Max side panel is currently open */
    isMaxOpen: boolean
    /** Function to open AI in a new tab */
    openAi: (initialPrompt?: string, context?: MaxOpenContext) => void
}

export function useOpenAi(): UseOpenAiReturn {
    const { sidePanelOpen, selectedTab } = useValues(sidePanelStateLogic)

    const isMaxOpen = sidePanelOpen && selectedTab === SidePanelTab.Max

    const openAi = (initialPrompt?: string, context?: MaxOpenContext): void => {
        void openAiPrompt(initialPrompt ?? '', {
            target: 'new-tab',
            autoSubmit: !!initialPrompt,
            uiContext: context ? convertToMaxUIContext(context) : undefined,
        })
    }

    return {
        isMaxOpen,
        openAi,
    }
}
