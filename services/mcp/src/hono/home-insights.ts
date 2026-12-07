import type { Schemas } from '@/api/generated'
import type { Context } from '@/tools/types'
import type { HomeInsight } from '@/ui-apps/apps/home-data'

import { captureHomeError, type HomeToolName, startDeadline } from './home-data-api'
import { summarizeInsightResult } from './home-insights-summary'

const GALLERY_SIZE = 6
const LOAD_TIMEOUT_MS = 3 * 1000

export interface HomeGallery {
    insights: HomeInsight[]
    failed: boolean
}

export async function loadHomeInsights(context: Context, projectId: string, tool: HomeToolName): Promise<HomeGallery> {
    let saved: Schemas.Insight[]
    const deadline = startDeadline(LOAD_TIMEOUT_MS)
    try {
        const page = await context.api.request<Schemas.PaginatedInsightList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(projectId)}/insights/`,
            // `force_cache` returns the cached result or no result, and never starts a query. The list
            // uses it by default too, but the API can change that default, so the request sets it.
            query: { saved: true, order: '-last_modified_at', refresh: 'force_cache', limit: GALLERY_SIZE },
            timeoutMs: LOAD_TIMEOUT_MS,
            signal: deadline.signal,
        })
        saved = Array.isArray(page.results) ? page.results : []
    } catch (error) {
        captureHomeError(context, 'home', error, tool)
        return { insights: [], failed: true }
    } finally {
        deadline.clear()
    }
    const baseUrl = context.api.getProjectBaseUrl(projectId)
    const insights = saved.map((insight) => ({
        short_id: insight.short_id,
        name: insight.name || insight.derived_name || 'Untitled insight',
        url: `${baseUrl}/insights/${insight.short_id}`,
        last_refresh: insight.last_refresh ?? null,
        summary: summarizeInsightResult(insight.query, insight.result),
    }))
    return { insights, failed: false }
}
