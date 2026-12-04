import { useValues } from 'kea'

import { NotFound } from 'lib/components/NotFound'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene, SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { DataHealthNeedsAttention } from './DataHealthNeedsAttention'
import { DataHealthRefreshButton } from './DataHealthRefreshButton'
import { DataHealthStats } from './DataHealthStats'

// The scene export leaves out `logic` on purpose. The children mount `dataHealthSceneLogic`, so a project
// without the flag gets the not-found page and sends no requests.
export const scene: SceneExport = {
    component: DataHealthScene,
    productKey: ProductKey.DATA_WAREHOUSE,
}

export function DataHealthScene(): JSX.Element {
    const { featureFlags, receivedFeatureFlags } = useValues(featureFlagLogic)

    // Refuse only once the flags have loaded, so a person who has the flag never sees a not-found page first.
    if (receivedFeatureFlags && !featureFlags[FEATURE_FLAGS.DATA_HEALTH]) {
        return <NotFound object="page" />
    }

    return (
        <SceneContent>
            <SceneTitleSection
                name={sceneConfigurations[Scene.DataHealth].name}
                description={sceneConfigurations[Scene.DataHealth].description}
                resourceType={{ type: 'health' }}
                actions={<DataHealthRefreshButton />}
            />
            <div data-quill className="@container/data-health flex flex-col gap-6">
                <DataHealthStats />
                <DataHealthNeedsAttention />
            </div>
        </SceneContent>
    )
}
