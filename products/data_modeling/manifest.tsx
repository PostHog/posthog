import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import { ProductManifest } from '~/types'

import type { ModelsSceneTab } from './frontend/modelsSceneLogic'
import type { NodeDetailSceneTab } from './frontend/nodeDetail/nodeDetailSceneLogic'

export const manifest: ProductManifest = {
    name: 'Data modeling',
    scenes: {
        NodeDetail: {
            name: 'Model detail',
            import: () => import('./frontend/nodeDetail/NodeDetailScene'),
            projectBased: true,
        },
    },
    routes: {
        '/models/:id': ['NodeDetail', 'nodeDetail'],
        '/models/:id/:tab': ['NodeDetail', 'nodeDetail'],
    },
    redirects: {
        '/models': (_params, searchParams, hashParams): string => {
            const catalogTabs: Record<string, string> = {
                models: 'tables',
                'data-quality': 'data-quality',
                lineage: 'lineage',
                usage: 'usage',
            }
            const { tab, ...otherParams } = searchParams
            const catalogTab = Object.hasOwn(catalogTabs, tab) ? catalogTabs[tab] : undefined
            return combineUrl(
                urls.dataCatalog(),
                catalogTab ? { ...otherParams, tab: catalogTab } : otherParams,
                hashParams
            ).url
        },
    },
    urls: {
        models: (tab?: ModelsSceneTab): string => (tab && tab !== 'overview' ? `/models?tab=${tab}` : '/models'),
        nodeDetail: (id: string, tab?: NodeDetailSceneTab): string => `/models/${id}${tab ? `/${tab}` : ''}`,
    },
    treeItemsMetadata: [],
}
