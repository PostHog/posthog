import { BindLogic, useValues } from 'kea'
import { Suspense, useMemo } from 'react'

import { Spinner } from '@posthog/quill'

import { lazyWithRetry } from 'lib/utils/retryImport'
import { SceneExport } from 'scenes/sceneTypes'

import { ProductKey } from '~/queries/schema/schema-general'
import { useSceneAgentPanel } from '~/scenes/max/useSceneAgentPanel'

import { buildDataCatalogAgentContext, DATA_CATALOG_AGENT_HEADLINES } from './dataCatalogAgentContext'
import { dataCatalogSceneLogic } from './dataCatalogSceneLogic'
import { metricsLogic } from './metricsLogic'

const DataCatalogSections = lazyWithRetry(() =>
    import('./DataCatalogSections').then((module) => ({ default: module.DataCatalogSections }))
)

export const scene: SceneExport = {
    component: DataCatalogScene,
    logic: dataCatalogSceneLogic,
    productKey: ProductKey.DATA_CATALOG,
}

export function DataCatalogScene(): JSX.Element {
    const { activeTab } = useValues(dataCatalogSceneLogic)
    const contextItems = useMemo(() => buildDataCatalogAgentContext(activeTab), [activeTab])

    useSceneAgentPanel({
        sceneKey: 'data-catalog',
        contextItems,
        headlines: DATA_CATALOG_AGENT_HEADLINES,
    })

    return (
        <BindLogic logic={metricsLogic} props={{}}>
            <Suspense fallback={<Spinner />}>
                <DataCatalogSections />
            </Suspense>
        </BindLogic>
    )
}
