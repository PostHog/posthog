import { useActions } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { RecommendationsActionLocation } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'

import { marketingSourceConnectUrl } from '../components/marketingSourceConnectUrl'
import { SEARCH_CONSOLE_MISSING_MESSAGE } from './recommendations'
import { recommendationsLogic } from './recommendationsLogic'

export function RecommendationConnectSearchConsole({
    location,
}: {
    location: RecommendationsActionLocation
}): JSX.Element {
    const { reportRecommendationsActionClicked } = useActions(recommendationsLogic)
    return (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded border px-3 py-2">
            <span className="min-w-48 flex-1 text-xs text-secondary">{SEARCH_CONSOLE_MISSING_MESSAGE}</span>
            <LemonButton
                size="xsmall"
                type="secondary"
                to={marketingSourceConnectUrl('GoogleSearchConsole', 'marketing_analytics_recommendations')}
                aria-label="Connect Google Search Console"
                data-attr="marketing-recommendations-data-gap-connect-search-console"
                sideIcon={null}
                onClick={() => reportRecommendationsActionClicked('connect_search_console', location)}
            >
                Connect
            </LemonButton>
        </div>
    )
}
