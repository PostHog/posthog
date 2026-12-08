import { availableOnboardingProducts } from 'lib/onboarding/utils'
import { urls } from 'scenes/urls'

import { ProductKey } from '~/queries/schema/schema-general'

export type ExploreVisualKind = 'ingest' | 'query' | 'inbox' | 'drive'
export type ExploreHighlightColor = 'blue' | 'orange' | 'green' | 'purple' | 'yellow'

export interface ExploreStoryChapter {
    id: string
    titlePrefix: string
    titleHighlight: string
    titleHighlightColor: ExploreHighlightColor
    titleSuffix?: string
    bodyBefore: string
    bodyHighlight: string
    bodyHighlightColor: ExploreHighlightColor
    bodyMiddle: string
    bodySquiggle: string
    bodyAfter: string
    visual: ExploreVisualKind
}

export interface ExploreLandingArea {
    id: 'ingest' | 'query' | 'monitor' | 'ship'
    label: string
    summary: string
    productKey: ProductKey
    url: string
}

function productUrl(productKey: ProductKey): string {
    return (
        availableOnboardingProducts[productKey as keyof typeof availableOnboardingProducts]?.url ??
        urls.projectHomepage()
    )
}

export const EXPLORE_STORY_CHAPTERS: ExploreStoryChapter[] = [
    {
        id: 'get_data_in',
        titlePrefix: 'Get your ',
        titleHighlight: 'data in',
        titleHighlightColor: 'blue',
        bodyBefore: 'PostHog ingests and stores your ',
        bodyHighlight: 'analytics, errors, replays, and business data',
        bodyHighlightColor: 'orange',
        bodyMiddle: ' so you and your ',
        bodySquiggle: 'agents',
        bodyAfter: ' can query and act on it from 1,500+ sources.',
        visual: 'ingest',
    },
    {
        id: 'query_data',
        titlePrefix: 'Query it with ',
        titleHighlight: 'your agent',
        titleHighlightColor: 'purple',
        titleSuffix: ' (or ours)',
        bodyBefore: 'PostHog builds a profile of every user and team. Explore with ',
        bodyHighlight: 'charts, funnels, and SQL',
        bodyHighlightColor: 'blue',
        bodyMiddle: ', ask PostHog AI, or connect Claude, Cursor, and Codex over ',
        bodySquiggle: 'MCP',
        bodyAfter: '.',
        visual: 'query',
    },
    {
        id: 'inbox_scouts',
        titlePrefix: 'Turn signals into ',
        titleHighlight: 'prioritized reports',
        titleHighlightColor: 'orange',
        bodyBefore: 'Scouts watch your product 24/7 and cluster ',
        bodyHighlight: 'errors, replays, and support tickets',
        bodyHighlightColor: 'yellow',
        bodyMiddle: ' into researched reports inside your ',
        bodySquiggle: 'Inbox',
        bodyAfter: ', with full context attached.',
        visual: 'inbox',
    },
    {
        id: 'let_posthog_drive',
        titlePrefix: 'Ship and ',
        titleHighlight: 'verify it worked',
        titleHighlightColor: 'green',
        bodyBefore: 'Roll out behind ',
        bodyHighlight: 'feature flags and experiments',
        bodyHighlightColor: 'blue',
        bodyMiddle: ', or let ',
        bodySquiggle: 'Self-Driving',
        bodyAfter: ' open the pull request for you to review and merge, then check the impact.',
        visual: 'drive',
    },
]

export const EXPLORE_LANDING_AREAS: ExploreLandingArea[] = [
    {
        id: 'ingest',
        label: 'Connect your data',
        summary: 'Sync Stripe, Postgres, and 1,500+ sources or install an SDK',
        productKey: ProductKey.DATA_WAREHOUSE,
        url: productUrl(ProductKey.DATA_WAREHOUSE),
    },
    {
        id: 'query',
        label: 'Query & explore',
        summary: 'Funnels, trends, SQL, session replay, and PostHog AI',
        productKey: ProductKey.PRODUCT_ANALYTICS,
        url: productUrl(ProductKey.PRODUCT_ANALYTICS),
    },
    {
        id: 'monitor',
        label: 'Monitor errors & AI',
        summary: 'Exceptions, logs, traces, and LLM observability',
        productKey: ProductKey.ERROR_TRACKING,
        url: productUrl(ProductKey.ERROR_TRACKING),
    },
    {
        id: 'ship',
        label: 'Ship & self-drive',
        summary: 'Feature flags, experiments, workflows, and Inbox',
        productKey: ProductKey.FEATURE_FLAGS,
        url: productUrl(ProductKey.FEATURE_FLAGS),
    },
]

export const TOTAL_EXPLORE_STEPS = EXPLORE_STORY_CHAPTERS.length + 1
