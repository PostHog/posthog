import { useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { RecommendationsActionLocation } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsLogic'

import { QuillRecommendationCountBadge } from './QuillRecommendationCountBadge'
import { QuillRecommendationDataGapList } from './QuillRecommendationDataGapList'
import { recommendationsLogic } from './recommendationsLogic'

export function QuillRecommendationDataGapButton({
    dataAttr,
    location,
}: {
    dataAttr: string
    location: RecommendationsActionLocation
}): JSX.Element {
    const { dataGapCount } = useValues(recommendationsLogic)
    return (
        <Popover>
            <PopoverTrigger render={<Button data-attr={dataAttr} />}>
                <IconInfo />
                <span>Improve recommendations</span>
                <QuillRecommendationCountBadge count={dataGapCount} maxDigits={1} />
            </PopoverTrigger>
            <PopoverContent align="start" className="w-112 max-w-screen">
                <QuillRecommendationDataGapList location={location} />
            </PopoverContent>
        </Popover>
    )
}
