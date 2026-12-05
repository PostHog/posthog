import { useActions, useValues } from 'kea'

import { IconArrowRight } from '@posthog/icons'
import { Button, CardGroup, Empty, EmptyDescription, EmptyHeader, EmptyTitle, Heading, Skeleton } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceId } from '../spaceTypes'
import { inboxSpaceUrl } from '../spaceUrls'
import { captureSpaceOverviewItemOpened } from './overviewAnalytics'
import { isForbiddenLoadError } from './overviewHelpers'
import { SpaceOverviewErrorCallout } from './SpaceOverviewErrorCallout'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewReportRow } from './SpaceOverviewReportRow'

export interface SpaceOverviewRecentReportsSectionProps {
    spaceId: SpaceId
}

export function SpaceOverviewRecentReportsSection({ spaceId }: SpaceOverviewRecentReportsSectionProps): JSX.Element {
    const overviewLogic = spaceOverviewLogic({ spaceId })
    const { recentReports, recentReportsResponseLoading, recentReportsError, recentReportsLoading } =
        useValues(overviewLogic)
    const { loadRecentReports } = useActions(overviewLogic)

    const recentReportsForbidden = isForbiddenLoadError(recentReportsError)

    return (
        <section className="flex flex-col gap-2" aria-labelledby="space-overview-recent-reports-heading">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <Heading size="base" render={<h2 id="space-overview-recent-reports-heading" className="m-0" />}>
                    Recent reports
                </Heading>
                <Button
                    variant="link-muted"
                    size="sm"
                    nativeButton={false}
                    render={
                        <LinkPrimitive
                            to={inboxSpaceUrl(spaceId, 'reports')}
                            onClick={() => captureSpaceOverviewItemOpened(spaceId, 'all_reports')}
                        />
                    }
                    data-attr="inbox-space-recent-reports-view-all"
                >
                    View all reports
                    <IconArrowRight />
                </Button>
            </div>

            {recentReportsLoading ? (
                <div
                    className="flex flex-col gap-2"
                    aria-busy="true"
                    aria-label="Loading recent reports"
                    data-attr="inbox-space-recent-reports-loading"
                >
                    <Skeleton className="h-14 w-full rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
            ) : (
                <>
                    {recentReportsError !== null && (
                        <SpaceOverviewErrorCallout
                            dataAttr="inbox-space-recent-reports-error"
                            description={
                                recentReportsForbidden
                                    ? 'You don’t have access to view reports in this space.'
                                    : 'Recent reports didn’t load. Check your connection and try again.'
                            }
                            onRetry={recentReportsForbidden ? undefined : () => loadRecentReports()}
                            retrying={recentReportsResponseLoading}
                            retryDataAttr="inbox-space-recent-reports-retry"
                        />
                    )}
                    {recentReports.length === 0 ? (
                        recentReportsError === null ? (
                            <Empty className="py-8" data-attr="inbox-space-recent-reports-empty">
                                <EmptyHeader>
                                    <EmptyTitle>No reports in this space yet</EmptyTitle>
                                    <EmptyDescription>
                                        Reports from scouts in this space and reports you add here will appear in this
                                        list.
                                    </EmptyDescription>
                                </EmptyHeader>
                            </Empty>
                        ) : null
                    ) : (
                        <CardGroup data-attr="inbox-space-recent-reports-list">
                            {recentReports.map((report) => (
                                <SpaceOverviewReportRow
                                    key={report.id}
                                    spaceId={spaceId}
                                    report={report}
                                    timestampField="created_at"
                                    section="recent_report"
                                />
                            ))}
                        </CardGroup>
                    )}
                </>
            )}
        </section>
    )
}
