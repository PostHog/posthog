import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { VisionUsageTab } from './components/VisionUsageTab'
import { visionPageSceneLogic } from './visionPageSceneLogic'

export const scene: SceneExport = {
    component: VisionUsageScene,
    logic: visionPageSceneLogic,
    paramsToProps: () => ({ page: 'usage' }),
    productKey: ProductKey.REPLAY_VISION,
}

export function VisionUsageScene(): JSX.Element {
    return (
        <SceneContent>
            <SceneTitleSection
                name="Usage"
                description="Credits used this period, by scanner."
                resourceType={{ type: 'replay_vision' }}
            />
            <VisionUsageTab />
        </SceneContent>
    )
}
