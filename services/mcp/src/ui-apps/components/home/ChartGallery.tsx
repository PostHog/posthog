import { useId } from 'react'

import * as chartHoggie from '@posthog/brand/hoggies/png/chart'
import {
    Button,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Heading,
} from '@posthog/quill'

import type { HomeInsight } from '../../apps/home-data'
import { useMcpChartTheme } from '../charts/theme'
import { Hoggie } from './Hoggie'
import type { HomeRetry } from './home-view'
import { type InsightAsk, InsightCard } from './InsightCard'

export function ChartGallery({
    insights,
    failed,
    retry,
    askFor,
    onOpen,
    onAsk,
}: {
    insights: HomeInsight[]
    failed: boolean
    retry: HomeRetry | null
    askFor: (insight: HomeInsight) => InsightAsk | null
    onOpen: (insight: HomeInsight) => void
    onAsk: (insight: HomeInsight) => void
}): JSX.Element {
    const headingId = useId()
    const theme = useMcpChartTheme()
    const now = Date.now()

    return (
        <section aria-labelledby={headingId} className="flex flex-col gap-3">
            <Heading size="base" render={<h2 id={headingId} />}>
                Your charts
            </Heading>
            {failed ? (
                <Empty>
                    <EmptyHeader>
                        <EmptyTitle>Couldn't load your charts</EmptyTitle>
                        <EmptyDescription>
                            {retry ? 'Try again, or open PostHog to see them.' : 'Open PostHog to see them.'}
                        </EmptyDescription>
                    </EmptyHeader>
                    {retry ? (
                        <EmptyContent>
                            <Button variant="outline" size="sm" loading={retry.retrying} onClick={retry.onRetry}>
                                Try again
                            </Button>
                        </EmptyContent>
                    ) : null}
                </Empty>
            ) : insights.length === 0 ? (
                <Empty>
                    <EmptyHeader>
                        <EmptyMedia>
                            <Hoggie image={chartHoggie} className="h-24" />
                        </EmptyMedia>
                        <EmptyTitle>No charts yet</EmptyTitle>
                        <EmptyDescription>Charts you save in PostHog show up here.</EmptyDescription>
                    </EmptyHeader>
                </Empty>
            ) : (
                <div className="grid grid-cols-1 gap-3 @lg:grid-cols-2 @3xl:grid-cols-3">
                    {insights.map((insight) => (
                        <InsightCard
                            key={insight.short_id}
                            insight={insight}
                            theme={theme}
                            now={now}
                            ask={askFor(insight)}
                            onOpen={() => onOpen(insight)}
                            onAsk={() => onAsk(insight)}
                        />
                    ))}
                </div>
            )}
        </section>
    )
}
