import { z } from 'zod'

import type { Context } from '@/core/context'
import { SKILL_COMMANDS } from '@/core/skill-commands'

export const PRODUCT_IDS = [
    'product-analytics',
    'web-analytics',
    'session-replay',
    'feature-flags',
    'experiments',
    'error-tracking',
    'surveys',
    'ai-observability',
    'mcp-analytics',
    'logs',
    'metrics',
    'tracing',
    'warehouse',
] as const

export type ProductId = (typeof PRODUCT_IDS)[number]

export const ProductIdSchema = z.enum(PRODUCT_IDS)

// `--products`: product ids separated by commas.
export const ProductListSchema = z.string().transform((raw, ctx) => {
    const ids = raw
        .split(',')
        .map((id) => id.trim().toLowerCase())
        .filter(Boolean)
    const unknown = ids.filter((id) => !ProductIdSchema.safeParse(id).success)

    if (ids.length === 0 || unknown.length > 0) {
        const message =
            unknown.length > 0 ? `Unknown product ID: ${unknown.join(', ')}.` : 'Pass at least one product ID.'
        ctx.issues.push({ code: 'custom', input: raw, message })
        return z.NEVER
    }

    return ids.flatMap((id) => ProductIdSchema.safeParse(id).data ?? [])
})

interface ProductInfo {
    label: string
    description: string
    // The product key PostHog records the intent under. It must be a value of `ProductKey` in
    // `frontend/src/queries/schema/schema-general.ts`, because the product intents API rejects any other.
    intent: string
    // The `posthog:instrument-*` skill that adds the product to an app, without the `posthog:` namespace.
    skill: string
    // Keywords for `hog skills search` when the skills library doesn't have `skill`.
    search: string
}

// What setup says about each product. The intent and the skill are names that PostHog and the skills
// library own, and some of them differ from the ID, such as `llm_analytics` for `ai-observability`.
const PRODUCTS: Record<ProductId, ProductInfo> = {
    'product-analytics': {
        label: 'Product analytics',
        description: 'Track events and chart how people use your product.',
        intent: 'product_analytics',
        skill: 'instrument-product-analytics',
        search: 'product analytics events',
    },
    'web-analytics': {
        label: 'Web analytics',
        description: 'See traffic, referrers, and top pages for your site.',
        intent: 'web_analytics',
        skill: 'instrument-web-analytics',
        search: 'web analytics',
    },
    'session-replay': {
        label: 'Session replay',
        description: 'Watch recordings of user sessions in your app.',
        intent: 'session_replay',
        skill: 'instrument-session-replay',
        search: 'session replay',
    },
    'feature-flags': {
        label: 'Feature flags',
        description: 'Turn features on for some users without a deploy.',
        intent: 'feature_flags',
        skill: 'instrument-feature-flags',
        search: 'feature flags',
    },
    experiments: {
        label: 'Experiments',
        description: 'Run A/B tests and see which version wins.',
        intent: 'experiments',
        skill: 'instrument-experiments',
        search: 'experiments',
    },
    'error-tracking': {
        label: 'Error tracking',
        description: 'Capture exceptions and see which ones affect users.',
        intent: 'error_tracking',
        skill: 'instrument-error-tracking',
        search: 'error tracking',
    },
    surveys: {
        label: 'Surveys',
        description: 'Ask users questions inside your app.',
        intent: 'surveys',
        skill: 'instrument-surveys',
        search: 'surveys',
    },
    'ai-observability': {
        label: 'AI observability',
        description: 'Track LLM calls, costs, and traces.',
        intent: 'llm_analytics',
        skill: 'instrument-llm-analytics',
        search: 'llm analytics',
    },
    'mcp-analytics': {
        label: 'MCP analytics',
        description: 'See which tools agents call on your MCP server.',
        intent: 'mcp_analytics',
        skill: 'instrument-mcp-analytics',
        search: 'mcp analytics',
    },
    logs: {
        label: 'Logs',
        description: "Send your app's logs to PostHog and search them.",
        intent: 'logs',
        skill: 'instrument-logs',
        search: 'logs',
    },
    metrics: {
        label: 'Metrics',
        description: 'Send metrics from your services and chart them.',
        intent: 'metrics',
        skill: 'instrument-metrics',
        search: 'metrics',
    },
    tracing: {
        label: 'Tracing',
        description: 'Follow requests across your services.',
        intent: 'tracing',
        skill: 'instrument-tracing',
        search: 'tracing',
    },
    warehouse: {
        label: 'Data warehouse',
        description: 'Query data from your other tools next to your events.',
        intent: 'data_warehouse',
        skill: 'instrument-data-warehouse',
        search: 'data warehouse source',
    },
}

const INSTRUMENT_PREFIX = 'posthog:instrument-'
export const INSTALL_SKILL = `${INSTRUMENT_PREFIX}integration`

export interface Product {
    id: ProductId
    label: string
    description: string
    // The `hog skills read` or `hog skills search` command for adding the product to an app.
    command: string
}

export function productLabel(id: ProductId): string {
    return PRODUCTS[id].label
}

export function productIntent(id: ProductId): string {
    return PRODUCTS[id].intent
}

// `skills` lists every `posthog:instrument-*` name the skills resolve, aliases included. A product whose
// skill name resolves points to it, and every other product points to a search, which works whether or
// not its skill exists.
function productList(skills: readonly string[]): Product[] {
    const known = new Set(skills)

    return PRODUCT_IDS.map((id) => {
        const { label, description, skill, search } = PRODUCTS[id]
        const command = known.has(`posthog:${skill}`) ? SKILL_COMMANDS.read(skill) : SKILL_COMMANDS.search(search)
        return { id, label, description, command }
    })
}

// The skill list downloads like any `hog skills read`. A failure leaves every product on a search.
export async function loadProducts(ctx: Context): Promise<Product[]> {
    let skills: readonly string[] = []
    try {
        const result = await (await ctx.skills()).instrumentSkills()
        skills = result.ok ? result.value.skills : []
    } catch {
        // `skills` stays empty.
    }
    return productList(skills)
}

// The products the person picked come first, in the order picked.
export function chosenFirst(products: readonly Product[], chosen: readonly ProductId[]): Product[] {
    const picked = chosen.flatMap((id) => products.filter((product) => product.id === id))
    return [...picked, ...products.filter((product) => !chosen.includes(product.id))]
}
