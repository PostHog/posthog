import { useValues } from 'kea'

import { IconInfo } from '@posthog/icons'
import { Spinner, Tooltip } from '@posthog/lemon-ui'
import { Sparkline } from '@posthog/quill-charts'

import { useChartTheme } from 'lib/charts/hooks'
import { cn } from 'lib/utils/css-classes'

import { DefinitionQueryUsageLogicProps, definitionQueryUsageLogic } from './definitionQueryUsageLogic'
import { formatQueryUsageChange, queryUsageChange, queryUsageSubtitle } from './queryUsageSummary'

/** The query usage stat in a definition page's header row, beside owner and verification status. */
export function DefinitionQueriesStat({ logicProps }: { logicProps: DefinitionQueryUsageLogicProps }): JSX.Element {
    const { queryUsage, queryUsageLoading } = useValues(definitionQueryUsageLogic(logicProps))
    const theme = useChartTheme()
    const change = queryUsage ? queryUsageChange(queryUsage) : null

    return (
        <div className="flex flex-col flex-1 basis-48 min-w-48" data-attr="definition-queries-stat">
            <h5>
                Queries · 30 days{' '}
                <Tooltip
                    title={`Query executions that used this ${logicProps.definitionType} in the last 30 days in the project's timezone, including today and cached insight views.`}
                >
                    <IconInfo className="text-sm" />
                </Tooltip>
            </h5>
            {queryUsageLoading ? (
                <Spinner textColored />
            ) : !queryUsage ? (
                <Tooltip title="Couldn't load the query count. Refresh the page to try again.">
                    <b>-</b>
                </Tooltip>
            ) : (
                <>
                    <div className="flex items-center gap-2">
                        <b>{queryUsage.total.toLocaleString()}</b>
                        {change && (
                            <span
                                className={cn(
                                    'text-xs font-semibold',
                                    change.value < 0 ? 'text-danger' : 'text-success'
                                )}
                            >
                                {formatQueryUsageChange(change.value)}
                            </span>
                        )}
                        <div className="h-5 w-30">
                            <Sparkline
                                data={queryUsage.daily.map((day) => day.count)}
                                labels={queryUsage.daily.map((day) => day.date)}
                                theme={theme}
                                height={20}
                                fillOpacity={0}
                                // The last day is today and still in progress.
                                dashedFromIndex={Math.max(0, queryUsage.daily.length - 2)}
                            />
                        </div>
                    </div>
                    <p className="text-secondary text-xs mt-1 mb-0">{queryUsageSubtitle(queryUsage)}</p>
                </>
            )}
        </div>
    )
}
