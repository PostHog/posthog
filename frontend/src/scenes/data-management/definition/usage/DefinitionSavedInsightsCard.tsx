import { useValues } from 'kea'

import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'

import {
    DefinitionInsightsLogicProps,
    DefinitionInsightsSummary,
    definitionInsightsLogic,
} from './definitionInsightsLogic'

const formatCount = (value: number): string => value.toLocaleString()

function dashboardsSubtitle(summary: DefinitionInsightsSummary, noun: string): string {
    if (summary.insightCount === 0) {
        return `No saved insights use this ${noun}`
    }
    const count = `${formatCount(summary.dashboardCount)}${summary.dashboardCountIsPartial ? '+' : ''}`
    return `On ${count} ${summary.dashboardCount === 1 && !summary.dashboardCountIsPartial ? 'dashboard' : 'dashboards'}`
}

export function DefinitionSavedInsightsCard({ logicProps }: { logicProps: DefinitionInsightsLogicProps }): JSX.Element {
    const { summary, summaryLoading, summaryFailed } = useValues(definitionInsightsLogic(logicProps))

    return (
        <AnalyticsMetricCard
            className="flex-1 basis-60"
            dataAttr="definition-usage-saved-insights"
            title="Saved insights"
            value={summary?.insightCount}
            formatValue={formatCount}
            showChange={false}
            subtitle={summary ? dashboardsSubtitle(summary, logicProps.definitionType) : undefined}
            loading={summaryLoading}
            error={summaryFailed ? "Couldn't load saved insights. Refresh the page to try again." : undefined}
        />
    )
}
