import { combineUrl } from 'kea-router'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { getRelativeNextPath } from 'lib/utils/url'
import { urls } from 'scenes/urls'

import { SavedInsightsTabs } from '~/types'

const SAVED_INSIGHTS_BACK_NAMES: Partial<Record<SavedInsightsTabs, string>> = {
    [SavedInsightsTabs.All]: 'All insights',
    [SavedInsightsTabs.Yours]: 'My insights',
}

export interface SavedInsightsBackLink {
    url: string
    name: string
}

/**
 * Validated return link back to the Insights list tab a user opened an insight from,
 * or null when absent or pointing outside `urls.savedInsights()`.
 */
export function savedInsightsBackLink(searchParams: Record<string, unknown>): SavedInsightsBackLink | null {
    const rawBackUrl = searchParams.backUrl
    if (typeof rawBackUrl !== 'string' || !rawBackUrl.startsWith('/')) {
        return null
    }
    const backUrl = getRelativeNextPath(rawBackUrl, window.location)
    if (!backUrl || removeProjectIdIfPresent(backUrl.split(/[?#]/)[0]) !== urls.savedInsights()) {
        return null
    }
    const backName = searchParams.backName
    return {
        url: backUrl,
        name: typeof backName === 'string' && backName ? backName : 'Product analytics',
    }
}

/**
 * Appends `backUrl` and `backName` query parameters when opening an insight from the
 * `All insights` or `My insights` list tabs so the scene back button returns there
 * instead of landing on the Product Analytics Home tab.
 */
export function withSavedInsightsBackLink(
    url: string,
    tab: SavedInsightsTabs,
    searchParams: Record<string, unknown> = {}
): string {
    const backName = SAVED_INSIGHTS_BACK_NAMES[tab]
    if (!backName) {
        return url
    }
    const { backUrl: _ignoredBackUrl, backName: _ignoredBackName, ...listParams } = searchParams
    const backUrl = combineUrl(urls.savedInsights(), { ...listParams, tab }).url
    return combineUrl(url, { backUrl, backName }).url
}
