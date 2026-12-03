import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { ProductKey } from '~/queries/schema/schema-general'

import { visionPageSceneLogic } from '../replay_scanners/visionPageSceneLogic'
import { ObservationSearch } from './ObservationSearch'

export const scene: SceneExport = {
    component: VisionSearchScene,
    logic: visionPageSceneLogic,
    paramsToProps: () => ({ page: 'search' }),
    productKey: ProductKey.REPLAY_VISION,
}

export function VisionSearchScene(): JSX.Element {
    return (
        <SceneContent>
            <SceneTitleSection
                name="Search observations"
                description="Find recordings by what happened in them, across every scanner's results."
                resourceType={{ type: 'replay_vision' }}
            />
            <ObservationSearch className="mt-2 w-4/5 mx-auto" />
        </SceneContent>
    )
}
