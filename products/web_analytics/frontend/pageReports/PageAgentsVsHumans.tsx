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
    const { compare, failed, notFoundPaths, notFoundPathsLoading } = useValues(logic)
    const { reload, clickNotFoundPath } = useActions(logic)
    const { pageMetrics, pageMetricsLoading, crawlersMeasured } = useValues(pageReportDetailLogic)

    return (
        <section data-attr="page-report-agents-vs-humans">
            <SearchAndAiSectionHeading description="People counted from pageviews next to AI agents counted from server log requests, for this page and its .md version.">
                Agents vs humans
            </SearchAndAiSectionHeading>
            {failed ? (
                <LemonBanner type="error" action={{ children: 'Try again', onClick: reload }}>
                    Couldn't load the agents vs humans comparison for this page.
                </LemonBanner>
            ) : (
                <div className="flex flex-col gap-4">
                    <PageAudienceCompareStrip
                        compare={compare}
                        bounceRate={pageMetrics?.bounceRate}
                        bounceRateLoading={pageMetricsLoading}
                        serverLogsMeasured={crawlersMeasured}
                    />
                    {crawlersMeasured === false ? null : (
                        <PagePerformanceCard
                            title="Where agents get stuck"
                            footer="Paths under this page that AI agents requested and got a 404, such as a guessed .md version. Redirect or publish them so agents find the content."
                        >
                            <AgentNotFoundPathsTable
                                rows={notFoundPaths}
                                loading={notFoundPathsLoading}
                                host={splitPageKey(props.pageKey).host}
                                onPathClick={clickNotFoundPath}
                            />
                        </PagePerformanceCard>
                    )}
                </div>
            )}
        </section>
    )
}
