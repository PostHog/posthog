import { useActions, useValues } from 'kea'
import { combineUrl } from 'kea-router'

import { LemonBanner, LemonButton, LemonSkeleton, LemonTable, Link } from '@posthog/lemon-ui'

import { pluralize } from 'lib/utils/strings'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { IMPLEMENTATION_USAGE_BUCKET, UsageBucket, usageOverviewLogic } from '../../logics/usageOverviewLogic'
import { SignalSourceProduct } from '../../types'
import { sourceProductLabel } from '../../utils/inboxSourceFilter'
import { AGENT_ROSTER_GROUPS } from '../config/agentRosterMeta'
import { RecordedSpend } from './RecordedSpend'

const ROSTER_SOURCE_PRODUCTS = new Set<string>(
    AGENT_ROSTER_GROUPS.flatMap((group) => group.agents.map((agent) => agent.sourceProduct))
)

interface BucketMeta {
    label: string
    description: string
    configUrl: string | null
}

function bucketMeta(sourceProduct: string): BucketMeta {
    if (sourceProduct === SignalSourceProduct.SignalsScout) {
        return {
            label: 'Scouts',
            description:
                'Usage for scout runs started and scout signals received in the last 30 days, including later research.',
            configUrl: urls.inbox('scouts'),
        }
    }
    if (sourceProduct === IMPLEMENTATION_USAGE_BUCKET) {
        return {
            label: 'Implementation',
            description: 'Usage for implementation tasks started in the last 30 days.',
            configUrl: null,
        }
    }
    return {
        label: sourceProductLabel(sourceProduct),
        description: 'Accumulated processing usage for signals received in the last 30 days, including later research.',
        // A hash param, because `source` is a report filter search param that the inbox keeps across tabs.
        configUrl: ROSTER_SOURCE_PRODUCTS.has(sourceProduct)
            ? combineUrl(urls.inbox('sources'), {}, { expandSource: sourceProduct }).url
            : null,
    }
}

export function UsageOverview(): JSX.Element {
    const { currentTeamId } = useValues(teamLogic)
    const logic = usageOverviewLogic({ teamId: currentTeamId ?? 0 })
    const { buckets, averagePerReport, loading, failed } = useValues(logic)
    const { loadUsage } = useActions(logic)
    const reports = averagePerReport.reportCount > 0 ? pluralize(averagePerReport.reportCount, 'report') : null

    if (failed) {
        return (
            <LemonBanner type="error" action={<LemonButton onClick={loadUsage}>Retry</LemonButton>}>
                Couldn't load usage.
            </LemonBanner>
        )
    }
    if (loading) {
        return <LemonSkeleton className="h-32 w-full" />
    }
    return (
        <div data-attr="usage-overview">
            <LemonTable<UsageBucket>
                dataSource={buckets}
                rowKey="sourceProduct"
                size="small"
                columns={[
                    {
                        title: 'Source',
                        key: 'source',
                        render: (_, { sourceProduct }) => {
                            const { label, configUrl } = bucketMeta(sourceProduct)
                            return configUrl ? (
                                <Link to={configUrl} data-attr="usage-overview-source-link" data-source={sourceProduct}>
                                    {label}
                                </Link>
                            ) : (
                                label
                            )
                        },
                    },
                    {
                        title: 'Usage',
                        key: 'usage',
                        align: 'right',
                        render: (_, { sourceProduct, amount }) => (
                            <RecordedSpend
                                amount={amount}
                                description={bucketMeta(sourceProduct).description}
                                linkToBreakdown={false}
                            />
                        ),
                    },
                ]}
                footer={
                    <div
                        className="flex items-baseline justify-between gap-x-4 px-4 py-2"
                        data-attr="usage-overview-average"
                    >
                        <span className="flex min-w-0 flex-wrap items-baseline gap-x-1">
                            <span className="font-semibold">Average per report</span>
                            {reports && (
                                <span className="text-secondary">
                                    across&nbsp;<span translate="no">{reports}</span>
                                </span>
                            )}
                        </span>
                        {reports ? (
                            <span className="shrink-0 whitespace-nowrap">
                                <RecordedSpend
                                    amount={averagePerReport.amount}
                                    description={`All usage in this table divided by the ${reports} that reached the inbox in the last 30 days.`}
                                    linkToBreakdown={false}
                                />
                            </span>
                        ) : (
                            <span className="text-secondary">No reports in the last 30 days</span>
                        )}
                    </div>
                }
            />
        </div>
    )
}
