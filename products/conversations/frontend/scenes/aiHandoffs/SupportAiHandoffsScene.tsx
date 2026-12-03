import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { useTodayPeopleTitle } from '~/layout/today/todayPeopleRows'
import { ProductKey } from '~/queries/schema/schema-general'

import { AiHandoffsFilters } from '../../components/AiHandoffsFilters/AiHandoffsFilters'
import { AiHandoffsTable } from '../../components/AiHandoffsTable/AiHandoffsTable'
import { ComposeTicketButton } from '../../components/ComposeTicket/ComposeTicketButton'
import { ScenesTabs } from '../../components/ScenesTabs'
import { supportEmptyState } from '../../emptyState/supportEmptyState'
import { aiHandoffsSceneLogic } from './aiHandoffsSceneLogic'

export const scene: SceneExport = {
    component: SupportAiHandoffsScene,
    logic: aiHandoffsSceneLogic,
    productKey: ProductKey.CONVERSATIONS,
    emptyState: supportEmptyState,
}

export function SupportAiHandoffsScene(): JSX.Element {
    const supportTitle = useTodayPeopleTitle('support')

    return (
        <SceneContent className="pb-4">
            <SceneTitleSection
                name={supportTitle?.name ?? 'Support'}
                description=""
                resourceType={supportTitle?.resourceType ?? { type: 'conversation' }}
                actions={<ComposeTicketButton />}
            />
            <ScenesTabs />
            <AiHandoffsFilters />
            <AiHandoffsTable />
        </SceneContent>
    )
}
