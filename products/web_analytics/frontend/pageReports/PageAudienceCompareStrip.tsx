import { Link } from 'lib/lemon-ui/Link'
import { percentage } from 'lib/utils/numbers'
import { PagePerformanceCard } from 'scenes/web-analytics/PagePerformanceCard'

import { WebPageDirectoryValue } from '~/queries/schema/schema-general'

import { formatShare } from 'products/web_analytics/frontend/searchAndAi/searchAndAiQueries'

import { PageAudienceCompare, formatAgentsPerHumanView } from './pageAudienceCompare'
import { valueChange } from './pageReportsUtils'
import { PageStatCard } from './PageStatCard'
import { TrendChange } from './TrendChange'

const SERVER_LOGS_DOCS_URL = 'https://posthog.com/docs/web-analytics/sending-http-logs'

export interface PageAudienceCompareStripProps {
    compare: PageAudienceCompare | null
    compareLoading: boolean
    bounceRate: number | null | undefined
    bounceRateLoading: boolean
    /** False when the project forwards no server logs, so no agent request can show up. */
    serverLogsMeasured: boolean | null
}

const trend = (value: WebPageDirectoryValue | undefined): JSX.Element | null => {
    const change = valueChange(value)
    return change !== null && change !== 0 ? (
        <TrendChange change={change} className="gap-0.5 text-xs tabular-nums" />
    ) : null
}

const share = (part: number | undefined, whole: number): string =>
    whole > 0 ? (formatShare(part ?? 0, whole) ?? '0%') : '-'

const previousTooltip = (value: WebPageDirectoryValue | undefined): string | undefined =>
    value?.previous != null ? `${value.previous.toLocaleString()} in the previous period` : undefined

export function PageAudienceCompareStrip({
    compare,
    compareLoading,
    bounceRate,
    bounceRateLoading,
    serverLogsMeasured,
}: PageAudienceCompareStripProps): JSX.Element {
    const loading = compareLoading || !compare
    const ratio = compare ? formatAgentsPerHumanView(compare) : null
    const requests = compare?.agentRequests.current ?? 0

    return (
        <div className="flex flex-col gap-4" data-attr="page-audience-compare">
            <PagePerformanceCard title="Humans" className="min-w-0 overflow-hidden">
                <div className="grid grid-cols-1 @min-[36rem]/main-content:grid-cols-3 divide-y @min-[36rem]/main-content:divide-y-0 @min-[36rem]/main-content:divide-x">
                    <PageStatCard
                        label="Visitors"
                        aside={trend(compare?.humanVisitors)}
                        value={compare?.humanVisitors.current.toLocaleString()}
                        detail="People who viewed this page"
                        tooltip={previousTooltip(compare?.humanVisitors)}
                        loading={loading}
                        data-attr="page-audience-compare-human-visitors"
                    />
                    <PageStatCard
                        label="Pageviews"
                        aside={trend(compare?.humanViews)}
                        value={compare?.humanViews.current.toLocaleString()}
                        detail="Views in a browser"
                        tooltip={previousTooltip(compare?.humanViews)}
                        loading={loading}
                        data-attr="page-audience-compare-human-views"
                    />
                    <PageStatCard
                        label="Bounce rate"
                        value={bounceRate != null ? percentage(bounceRate, 0) : '-'}
                        detail="Visits that started here and left"
                        loading={bounceRateLoading}
                        data-attr="page-audience-compare-human-bounce-rate"
                    />
                </div>
            </PagePerformanceCard>
            <PagePerformanceCard
                title="AI agents"
                className="min-w-0 overflow-hidden"
                footer="AI assistants and AI search, counted from server logs. AI crawlers are listed below."
            >
                {serverLogsMeasured === false ? (
                    <div className="px-4 py-3 text-sm text-secondary flex-1">
                        AI agents rarely run the PostHog snippet, so they only show up when your server logs are
                        forwarded to PostHog.{' '}
                        <Link to={SERVER_LOGS_DOCS_URL} target="_blank">
                            Learn how to forward server logs
                        </Link>
                    </div>
                ) : (
                    <div className="grid grid-cols-2 @min-[48rem]/main-content:grid-cols-4 divide-x divide-y @min-[48rem]/main-content:divide-y-0">
                        <PageStatCard
                            label="Clients"
                            aside={trend(compare?.agentClients)}
                            value={compare?.agentClients.current.toLocaleString()}
                            detail={
                                compare?.agentFamilies
                                    ? `From ${compare.agentFamilies.toLocaleString()} ${compare.agentFamilies === 1 ? 'agent' : 'agents'}`
                                    : 'No agents in this period'
                            }
                            tooltip={compare?.agentNames.length ? compare.agentNames.join(', ') : undefined}
                            loading={loading}
                            data-attr="page-audience-compare-agent-clients"
                        />
                        <PageStatCard
                            label="Requests"
                            aside={trend(compare?.agentRequests)}
                            value={compare?.agentRequests.current.toLocaleString()}
                            detail={ratio ? `${ratio} for every human pageview` : 'Requests to the server'}
                            tooltip={previousTooltip(compare?.agentRequests)}
                            loading={loading}
                            data-attr="page-audience-compare-agent-requests"
                        />
                        <PageStatCard
                            label="Markdown"
                            value={share(compare?.agentMarkdownRequests, requests)}
                            detail="Requests for the .md version"
                            loading={loading}
                            data-attr="page-audience-compare-agent-markdown"
                        />
                        <PageStatCard
                            label="Not found"
                            value={share(compare?.agentNotFound, requests)}
                            detail="Requests that returned 404"
                            tooltip={
                                compare?.agentNotFound
                                    ? `${compare.agentNotFound.toLocaleString()} of ${requests.toLocaleString()} requests`
                                    : undefined
                            }
                            loading={loading}
                            data-attr="page-audience-compare-agent-not-found"
                        />
                    </div>
                )}
            </PagePerformanceCard>
        </div>
    )
}
