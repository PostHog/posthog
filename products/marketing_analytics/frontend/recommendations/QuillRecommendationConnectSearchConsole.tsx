import { useActions } from 'kea'

import { Button, Item, ItemActions, ItemContent, ItemDescription } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { RecommendationsActionLocation } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'

import { marketingSourceConnectUrl } from '../components/marketingSourceConnectUrl'
import { SEARCH_CONSOLE_MISSING_MESSAGE } from './recommendations'
import { recommendationsLogic } from './recommendationsLogic'

export function QuillRecommendationConnectSearchConsole({
    location,
}: {
    location: RecommendationsActionLocation
}): JSX.Element {
    const { reportRecommendationsActionClicked } = useActions(recommendationsLogic)
    return (
        <Item variant="outline" size="sm" className="flex-wrap">
            <ItemContent>
                <ItemDescription>{SEARCH_CONSOLE_MISSING_MESSAGE}</ItemDescription>
            </ItemContent>
            <ItemActions>
                <Button
                    variant="outline"
                    render={
                        <LinkPrimitive
                            to={marketingSourceConnectUrl('GoogleSearchConsole', 'marketing_analytics_recommendations')}
                        />
                    }
                    aria-label="Connect Google Search Console"
                    data-attr="marketing-recommendations-data-gap-connect-search-console"
                    onClick={() => reportRecommendationsActionClicked('connect_search_console', location)}
                >
                    Connect
                </Button>
            </ItemActions>
        </Item>
    )
}
