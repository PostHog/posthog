import { useValues } from 'kea'

import { useChartTheme } from 'lib/charts/hooks'
import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'
import { dayjs } from 'lib/dayjs'

import { DefinitionQueryUsageLogicProps, definitionQueryUsageLogic } from './definitionQueryUsageLogic'
import { queryUsageChange, queryUsageSubtitle } from './queryUsageSummary'

const formatCount = (value: number): string => value.toLocaleString()

export function DefinitionQueriesCard({ logicProps }: { logicProps: DefinitionQueryUsageLogicProps }): JSX.Element {
    const { queryUsage, queryUsageLoading, queryUsageFailed } = useValues(definitionQueryUsageLogic(logicProps))
    const theme = useChartTheme()
    const daily = queryUsage?.daily ?? []

    return (
        <AnalyticsMetricCard
            className="flex-1 basis-60"
            dataAttr="definition-usage-queries"
            title="Queries"
            value={queryUsage?.total}
            formatValue={formatCount}
            change={queryUsage ? queryUsageChange(queryUsage) : null}
            changeBesideValue
            changeTooltip="Change vs. the 30 days before"
            hoverChangeFromPreviousPoint
            restingSubtitle={queryUsage ? queryUsageSubtitle(queryUsage) : undefined}
            data={daily.map((day) => day.count)}
            labels={daily.map((day) => day.date)}
            formatLabel={(label) => dayjs(label).format('MMM D')}
            theme={theme}
            sparklineHeight={48}
            // The last day is today and still in progress.
            sparklineDashedFromIndex={Math.max(0, daily.length - 2)}
            loading={queryUsageLoading}
            // A null usage means the counts did not load in time.
            error={
                queryUsageFailed || (!queryUsageLoading && !queryUsage)
                    ? "Couldn't load the query count. Refresh the page to try again."
                    : undefined
            }
        />
    )
}
