import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { clustersEmptyState } from '../emptyState/clustersEmptyState'
import { clustersLogic } from './clustersLogic'
import { ClustersView } from './ClustersView'

export const scene: SceneExport = {
    component: AIObservabilityClustersScene,
    logic: clustersLogic,
    productKey: ProductKey.AI_OBSERVABILITY,
    emptyState: clustersEmptyState,
}

export function AIObservabilityClustersScene(): JSX.Element {
    return (
        <SceneContent>
            <SceneTitleSection
                name="Patterns"
                description="Find recurring patterns in your traces and generations."
                resourceType={{ type: 'llm_clusters' }}
            />
            <ClustersView />
        </SceneContent>
    )
}
