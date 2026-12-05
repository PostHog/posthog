/**
 * Product manifest for aeo. The AI visibility page itself is a web analytics tab, so this manifest only lists it
 * as a product of its own.
 */
import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { ProductItemCategory, ProductKey } from '~/queries/schema/schema-general'
import { FileSystemIconColor, ProductManifest } from '~/types'

import { AI_VISIBILITY_STAGE } from 'products/web_analytics/frontend/contentAutopilot/aiVisibilityStage'

export const manifest: ProductManifest = {
    name: 'AEO',
    scenes: {},
    routes: {},
    redirects: {},
    urls: {},
    fileSystemTypes: {},
    treeItemsNew: [],
    treeItemsProducts: [
        {
            path: 'AI visibility',
            intents: [ProductKey.WEB_ANALYTICS],
            category: ProductItemCategory.ANALYTICS,
            href: urls.webAnalyticsContentAutopilot(),
            searchKeywords: ['aeo', 'llm citations', 'chatgpt', 'answer engine optimization'],
            iconType: 'web_analytics',
            iconColor: [
                'var(--color-product-web-analytics-light)',
                'var(--color-product-web-analytics-dark)',
            ] as FileSystemIconColor,
            tags: [AI_VISIBILITY_STAGE],
            flag: FEATURE_FLAGS.WEB_ANALYTICS_CONTENT_AUTOPILOT,
        },
    ],
}
