import { ProductManifest } from '../../frontend/src/types'

export const manifest: ProductManifest = {
    name: 'Meep',
    scenes: {
        Meep: { name: 'Meep', projectBased: true, import: () => import('./frontend/MeepScene') },
    },
    routes: {
        '/meep': ['Meep', 'meep'],
        '/meep/hogs/:id': ['Meep', 'meepHog'],
    },
    redirects: {},
    urls: {
        meep: (): string => '/meep',
        meepHog: (id: string): string => `/meep/hogs/${encodeURIComponent(id)}`,
    },
    fileSystemTypes: {},
    treeItemsNew: [],
    treeItemsProducts: [],
}
