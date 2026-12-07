import { useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
import { LemonBadge, LemonButton, LemonDropdown } from '@posthog/lemon-ui'

import { RecommendationsActionLocation } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'

import { RecommendationDataGapList } from './RecommendationDataGapList'
import { recommendationsLogic } from './recommendationsLogic'

export function RecommendationDataGapButton({
    dataAttr,
    location,
}: {
    dataAttr: string
    location: RecommendationsActionLocation
}): JSX.Element {
    const { dataGapCount } = useValues(recommendationsLogic)
    return (
        <LemonDropdown closeOnClickInside={false} overlay={<RecommendationDataGapList location={location} />}>
            <LemonButton
                size="small"
                type="tertiary"
                icon={<IconInfo />}
                sideIcon={<LemonBadge.Number count={dataGapCount} status="muted" />}
                data-attr={dataAttr}
            >
                Improve recommendations
            </LemonButton>
        </LemonDropdown>
    )
}
