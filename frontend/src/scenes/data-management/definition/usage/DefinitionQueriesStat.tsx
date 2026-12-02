import { useValues } from 'kea'

import { DefinitionHeaderStat } from './DefinitionHeaderStat'
import { DefinitionQueryUsageLogicProps, definitionQueryUsageLogic } from './definitionQueryUsageLogic'
import { queryUsageChange, queryUsageSubtitle } from './queryUsageSummary'

/** The query usage stat in a definition page's header row, beside owner and verification status. */
export function DefinitionQueriesStat({ logicProps }: { logicProps: DefinitionQueryUsageLogicProps }): JSX.Element {
    const { queryUsage, queryUsageLoading } = useValues(definitionQueryUsageLogic(logicProps))

    return (
        <DefinitionHeaderStat
            title="Queries · 30 days"
            tooltip={`Query executions that used this ${logicProps.definitionType} in the last 30 days in the project's timezone, including today and cached insight views.`}
            dataAttr="definition-queries-stat"
            loading={queryUsageLoading}
            failedMessage="Couldn't load the query count. Refresh the page to try again."
            value={queryUsage?.total ?? null}
            change={queryUsage ? (queryUsageChange(queryUsage)?.value ?? null) : null}
            daily={
                queryUsage
                    ? {
                          labels: queryUsage.daily.map((day) => day.date),
                          data: queryUsage.daily.map((day) => day.count),
                      }
                    : null
            }
            subtitle={queryUsage ? queryUsageSubtitle(queryUsage) : null}
        />
    )
}
