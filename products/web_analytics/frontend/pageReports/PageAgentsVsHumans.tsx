import { useActions, useMountedLogic, useValues } from 'kea'

import { LemonBanner } from '@posthog/lemon-ui'

import { PagePerformanceCard } from 'scenes/web-analytics/PagePerformanceCard'

import { SearchAndAiSectionHeading } from 'products/web_analytics/frontend/searchAndAi/SearchAndAiSectionHeading'

import { AgentNotFoundPathsTable } from './AgentNotFoundPathsTable'
import { pageAudienceCompareLogic } from './pageAudienceCompareLogic'
import { PageAudienceCompareStrip } from './PageAudienceCompareStrip'
import { pageReportDetailLogic } from './pageReportDetailLogic'
import { splitPageKey } from './pageReportsUtils'

export function PageAgentsVsHumans(): JSX.Element {
    const { props } = useMountedLogic(pageReportDetailLogic)
    const logic = pageAudienceCompareLogic(props)
    const { compare, compareLoading, compareFailed, notFoundPaths, notFoundPathsLoading, notFoundPathsFailed } =
        useValues(logic)
    const { loadCompare, loadNotFoundPaths, clickNotFoundPath } = useActions(logic)
    const { pageMetrics, pageMetricsLoading, crawlersMeasured } = useValues(pageReportDetailLogic)

    return (
        <section data-attr="page-report-agents-vs-humans">
            <SearchAndAiSectionHeading description="People counted from pageviews next to AI agents counted from server log requests, for this page and its .md version.">
                Agents vs humans
            </SearchAndAiSectionHeading>
            <div className="flex flex-col gap-4">
                {compareFailed ? (
                    <LemonBanner type="error" action={{ children: 'Try again', onClick: () => loadCompare(null) }}>
                        Couldn't load the agents vs humans comparison for this page.
                    </LemonBanner>
                ) : (
                    <PageAudienceCompareStrip
                        compare={compare}
                        compareLoading={compareLoading}
                        bounceRate={pageMetrics?.bounceRate}
                        bounceRateLoading={pageMetricsLoading}
                        serverLogsMeasured={crawlersMeasured}
                    />
                )}
                {crawlersMeasured === false ? null : (
                    <PagePerformanceCard
                        title="Where agents get stuck"
                        footer="Paths under this page that AI agents requested and got a 404, such as a guessed .md version. Redirect or publish them so agents find the content."
                    >
                        {notFoundPathsFailed ? (
                            <LemonBanner
                                type="error"
                                className="m-3"
                                action={{ children: 'Try again', onClick: () => loadNotFoundPaths(null) }}
                            >
                                Couldn't load the paths agents got a 404 on.
                            </LemonBanner>
                        ) : (
                            <AgentNotFoundPathsTable
                                rows={notFoundPaths}
                                loading={notFoundPathsLoading}
                                host={splitPageKey(props.pageKey).host}
                                onPathClick={clickNotFoundPath}
                            />
                        )}
                    </PagePerformanceCard>
                )}
            </div>
        </section>
    )
}
