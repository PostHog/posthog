import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import { ProductManifest } from '../../frontend/src/types'

export const manifest: ProductManifest = {
    name: 'Hogs',
    scenes: {
        Hogs: { name: 'Hogs', projectBased: true, import: () => import('./frontend/HogsScene') },
    },
    routes: {
        '/hogs': ['Hogs', 'hogs'],
        '/hogs/:id': ['Hogs', 'hogsHog'],
    },
    redirects: {
        '/meep': (_params, searchParams, hashParams) => combineUrl(urls.hogs(), searchParams, hashParams).url,
        '/meep/hogs/:id': (params, searchParams, hashParams) =>
            combineUrl(urls.hogsHog(params.id), searchParams, hashParams).url,
    },
    urls: {
        hogs: (): string => '/hogs',
        hogsHog: (id: string): string => `/hogs/${encodeURIComponent(id)}`,
    },
    fileSystemTypes: {},
    treeItemsNew: [],
    treeItemsProducts: [],
}
