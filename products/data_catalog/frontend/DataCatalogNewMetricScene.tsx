import { SceneExport } from 'scenes/sceneTypes'

import { dataCatalogNewMetricSceneLogic } from './dataCatalogNewMetricSceneLogic'
import { QuillDataCatalogNewMetricScene } from './QuillDataCatalogNewMetricScene'

export const scene: SceneExport = {
    component: DataCatalogNewMetricScene,
    logic: dataCatalogNewMetricSceneLogic,
}

export function DataCatalogNewMetricScene(): JSX.Element {
    return <QuillDataCatalogNewMetricScene />
}
