import { Fragment, useMemo } from 'react'

import { ProportionBar, TooltipFooter, TooltipSurface, TooltipSwatch } from '@posthog/quill-charts'
import type { ProportionBarConfig, Series } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { getColorVar } from 'lib/colors'
import { pluralize } from 'lib/utils/strings'

import type { AEORankedBrandApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { formatShare, sentimentEnds } from './shares'

type SentimentShares = Pick<
    AEORankedBrandApi,
    'sentiment_scored' | 'positive_share' | 'neutral_share' | 'negative_share'
>

// A table cell has room for the bar only, so the shares go in one tooltip for the whole bar.
const CONFIG: ProportionBarConfig = { barHeight: 8, barCornerRadius: 4, legend: { show: false } }

/** The positive, neutral and negative split of a brand's scored answers as one bar, with the positive and negative
 *  shares beside it. The tooltip holds all three shares and their base. */
export const ContentAutopilotSentimentShareBar = ({ brand }: { brand: SentimentShares }): JSX.Element => {
    const theme = useChartTheme()
    // Read on every render so the colors follow the color mode.
    const positive = getColorVar('success')
    const neutral = getColorVar('muted')
    const negative = getColorVar('danger')
    const series = useMemo<Series[]>(
        () => [
            { key: 'positive', label: 'Positive', color: positive, data: [brand.positive_share ?? 0] },
            { key: 'neutral', label: 'Neutral', color: neutral, data: [brand.neutral_share ?? 0] },
            { key: 'negative', label: 'Negative', color: negative, data: [brand.negative_share ?? 0] },
        ],
        [brand, positive, neutral, negative]
    )

    if (brand.sentiment_scored === 0 || brand.positive_share === null) {
        return <span className="block text-right text-muted-foreground">-</span>
    }
    const [positiveEnd, negativeEnd] = sentimentEnds(brand.positive_share, brand.negative_share)
    return (
        <div className="flex w-full min-w-24 items-center gap-2">
            {/* The chart fills its container, so the container sets the bar's height. */}
            <div className="h-2 min-w-16 flex-1">
                <ProportionBar
                    series={series}
                    theme={theme}
                    config={CONFIG}
                    tooltip={() => (
                        <TooltipSurface>
                            <div className="grid grid-cols-[auto_1fr_auto] items-center gap-x-2 gap-y-0.5">
                                {series.map((part) => (
                                    <Fragment key={part.key}>
                                        <TooltipSwatch color={part.color ?? ''} />
                                        <span>{part.label}</span>
                                        <span className="text-right tabular-nums">{formatShare(part.data[0])}</span>
                                    </Fragment>
                                ))}
                            </div>
                            <TooltipFooter>
                                Out of {pluralize(brand.sentiment_scored, 'answer')} with a sentiment
                            </TooltipFooter>
                        </TooltipSurface>
                    )}
                    dataAttr="content-autopilot-rankings-sentiment-bar"
                />
            </div>
            <span className="shrink-0 text-right text-xs leading-tight whitespace-nowrap tabular-nums">
                <span className="block">{positiveEnd}</span>
                <span className="block text-muted-foreground">{negativeEnd}</span>
            </span>
        </div>
    )
}
