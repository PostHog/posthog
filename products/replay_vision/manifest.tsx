import { combineUrl } from 'kea-router'

import { urls } from 'scenes/urls'

import { FileSystemIconType, ProductItemCategory, ProductKey } from '~/queries/schema/schema-general'

import { FileSystemIconColor, ProductManifest } from '../../frontend/src/types'

export const manifest: ProductManifest = {
    name: 'ReplayVision',
    scenes: {
        ReplayVision: {
            name: 'Replay vision',
            import: () => import('./frontend/replay_scanners/VisionHomeScene'),
            projectBased: true,
            cloudOnly: true,
            description:
                'Set up AI scanners that automatically analyze new session recordings as they come in. Each result emits a queryable event.',
            iconType: 'replay_vision',
            layout: 'app-container',
            docsHref: 'https://posthog.com/docs/replay-vision',
        },
        ReplayVisionSearch: {
            name: 'Replay vision search',
            import: () => import('./frontend/search/VisionSearchScene'),
            projectBased: true,
            cloudOnly: true,
            iconType: 'replay_vision',
            layout: 'app-container',
        },
        ReplayVisionUsage: {
            name: 'Replay vision usage',
            import: () => import('./frontend/replay_scanners/VisionUsageScene'),
            projectBased: true,
            cloudOnly: true,
            iconType: 'replay_vision',
            layout: 'app-container',
        },
        ReplayVisionScanner: {
            name: 'Replay vision scanner',
            import: () => import('./frontend/replay_scanners/ReplayScanner'),
            projectBased: true,
            cloudOnly: true,
            iconType: 'replay_vision',
            layout: 'app-container',
        },
        ReplayVisionScannerEditor: {
            name: 'Replay vision scanner editor',
            import: () => import('./frontend/replay_scanners/ScannerEditorScene'),
            projectBased: true,
            cloudOnly: true,
            iconType: 'replay_vision',
            layout: 'app-container',
        },
        ReplayVisionObservation: {
            name: 'Replay vision observation',
            import: () => import('./frontend/observations/ReplayObservation'),
            projectBased: true,
            cloudOnly: true,
            iconType: 'replay_vision',
            layout: 'app-container',
        },
    },
    routes: {
        '/replay-vision': ['ReplayVision', 'replayVision'],
        // Listed before `/replay-vision/:id`, which would otherwise read these as scanner ids.
        '/replay-vision/search': ['ReplayVisionSearch', 'replayVisionSearch'],
        '/replay-vision/usage': ['ReplayVisionUsage', 'replayVisionUsage'],
        '/replay-vision/observations/:observationId': ['ReplayVisionObservation', 'replayVisionObservation'],
        '/replay-vision/:id/goal': ['ReplayVisionScannerEditor', 'replayVisionScannerGoal'],
        '/replay-vision/:id/overview': ['ReplayVisionScannerEditor', 'replayVisionScannerOverview'],
        '/replay-vision/:id/details': ['ReplayVisionScannerEditor', 'replayVisionScannerDetails'],
        '/replay-vision/:id/configure': ['ReplayVisionScannerEditor', 'replayVisionScannerConfigure'],
        '/replay-vision/:id/triggers': ['ReplayVisionScannerEditor', 'replayVisionScannerTriggers'],
        '/replay-vision/:id/budget': ['ReplayVisionScannerEditor', 'replayVisionScannerBudget'],
        '/replay-vision/:id': ['ReplayVisionScanner', 'replayVision'],
    },
    redirects: {
        // People guess the product sits under replay. Without this, `/replay/vision` matches
        // `/replay/:id` and shows "Recording not found".
        '/replay/vision': '/replay-vision',
        // Bookmarks and docs still link to the goal step's old path.
        '/replay-vision/:id/template': ({ id }, searchParams, hashParams) =>
            combineUrl(`/replay-vision/${id}/goal`, searchParams, hashParams).url,
    },
    urls: {
        replayVision:
            /** @param id A UUID or 'new'. Omit for the scanner list page. */
            (id?: string): string => (id ? `/replay-vision/${id}` : '/replay-vision'),
        replayVisionSearch: (): string => '/replay-vision/search',
        replayVisionUsage: (): string => '/replay-vision/usage',
        replayVisionNewScanner: (): string => '/replay-vision/new/goal',
        replayVisionScannerGoal: (id: string): string => `/replay-vision/${id}/goal`,
        replayVisionScannerOverview: (id: string): string => `/replay-vision/${id}/overview`,
        replayVisionScannerDetails: (id: string): string => `/replay-vision/${id}/details`,
        replayVisionScannerConfigure: (id: string): string => `/replay-vision/${id}/configure`,
        replayVisionScannerTriggers: (id: string): string => `/replay-vision/${id}/triggers`,
        replayVisionScannerBudget: (id: string): string => `/replay-vision/${id}/budget`,
        replayVisionObservation: (observationId: string): string => `/replay-vision/observations/${observationId}`,
    },
    fileSystemTypes: {},
    treeItemsNew: [],
    treeItemsProducts: [
        {
            path: 'Replay vision',
            category: ProductItemCategory.PRODUCT_ENGINEERING,
            intents: [ProductKey.REPLAY_VISION],
            type: 'replay_vision',
            iconType: 'replay_vision' as FileSystemIconType,
            iconColor: [
                'var(--color-product-session-replay-light)',
                'var(--color-product-session-replay-dark)',
            ] as FileSystemIconColor,
            href: urls.replayVision(),
            searchKeywords: ['scanners', 'observations'],
            searchTabs: [
                { name: 'Search', href: urls.replayVisionSearch() },
                { name: 'Usage', href: urls.replayVisionUsage() },
            ],
            sceneKey: 'ReplayVision',
            sceneKeys: ['ReplayVision', 'ReplayVisionSearch', 'ReplayVisionUsage', 'ReplayVisionScanner'],
        },
    ],
}
