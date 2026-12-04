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
    urls: {
        hogs: (): string => '/hogs',
        hogsHog: (id: string): string => `/hogs/${encodeURIComponent(id)}`,
    },
    fileSystemTypes: {},
    treeItemsNew: [],
    treeItemsProducts: [],
}
