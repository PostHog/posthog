import { useValues } from 'kea'

import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'

import type { PropertyUsageEntryApi } from '~/generated/core/api.schemas'

import { definitionInsightsLogic } from './definitionInsightsLogic'
import { DefinitionSavedInsightsCard } from './DefinitionSavedInsightsCard'
import { DefinitionUsageInsightsTable } from './DefinitionUsageInsightsTable'
import { DefinitionUsageSection } from './DefinitionUsageSection'
import { propertyUsageLogic } from './propertyUsageLogic'

export function PropertyDefinitionUsage({ entry }: { entry: PropertyUsageEntryApi }): JSX.Element {
    const { queryCount, queryCountLoading, queryCountFailed } = useValues(propertyUsageLogic({ entry }))
    const insightsLogicProps = { definitionType: 'property' as const, name: entry.name }
    const { summary } = useValues(definitionInsightsLogic(insightsLogicProps))

    return (
        <DefinitionUsageSection
            noun="property"
            cards={
                <>
                    <AnalyticsMetricCard
                        className="flex-1 basis-60"
                        dataAttr="definition-usage-queries"
                        title="Queries"
                        value={queryCount ?? undefined}
                        formatValue={(value) => value.toLocaleString()}
                        showChange={false}
                        subtitle={queryCount === 0 ? 'Not queried in the last 30 days' : 'In the last 30 days'}
                        loading={queryCountLoading}
                        error={
                            queryCountFailed
                                ? "Couldn't load the query count. Refresh the page to try again."
                                : undefined
                        }
                    />
                    <DefinitionSavedInsightsCard logicProps={insightsLogicProps} />
                </>
            }
        >
            {summary?.insightCount !== 0 && <DefinitionUsageInsightsTable logicProps={insightsLogicProps} />}
        </DefinitionUsageSection>
    )
}
