import { useValues } from 'kea'
import { useMemo } from 'react'

import { SceneExport } from 'scenes/sceneTypes'

import { useSceneAgentPanel } from '~/scenes/max/useSceneAgentPanel'

import { buildDataCatalogMetricAgentContext, DATA_CATALOG_METRIC_AGENT_HEADLINES } from './dataCatalogAgentContext'
import { dataCatalogMetricSceneLogic, DataCatalogMetricSceneLogicProps } from './dataCatalogMetricSceneLogic'
import { QuillDataCatalogMetricScene } from './QuillDataCatalogMetricScene'

export const scene: SceneExport<DataCatalogMetricSceneLogicProps> = {
    component: DataCatalogMetricScene,
    logic: dataCatalogMetricSceneLogic,
    paramsToProps: ({ params: { name } }) => ({ name: name ?? '' }),
}

export function DataCatalogMetricScene({ name }: DataCatalogMetricSceneLogicProps): JSX.Element {
    const { metric, editingDefinition, draftMarkdown } = useValues(dataCatalogMetricSceneLogic)
    const contextItems = useMemo(
        () => buildDataCatalogMetricAgentContext(name, editingDefinition ? draftMarkdown : null),
        [draftMarkdown, editingDefinition, name]
    )

    useSceneAgentPanel({
        sceneKey: 'data-catalog',
        contextItems,
        headlines: DATA_CATALOG_METRIC_AGENT_HEADLINES,
        active: !!metric,
    })

    return <QuillDataCatalogMetricScene name={name} />
}
