import { useActions, useValues } from 'kea'
import { useEffect, useRef } from 'react'

import { IconList } from '@posthog/icons'
import {
    Button,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import 'scenes/project-homepage/today/Today.scss'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { QuillReportRow } from '../../inbox/components/cards/QuillReportRow'
import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { reportListLogic } from '../../inbox/logics/reportListLogic'
import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { inboxSpaceUrl } from '../spaceUrls'
import { spaceReportSectionKey, spaceReportsListLogicProps } from './reportSpaceIds'
import { ReportSpacesDialog } from './ReportSpacesDialog'
import { reportSpacesDialogLogic } from './reportSpacesDialogLogic'

export interface SpaceReportsTabProps {
    spaceId: SpaceId
}

function SpaceReportsTabContent({ spaceId }: SpaceReportsTabProps): JSX.Element {
    const listLogic = reportListLogic(spaceReportsListLogicProps(spaceId))
    const { reports, count, isLoaded, reportsResponseLoading, reportsLoadFailed, pageLoadFailed, hasMore } =
        useValues(listLogic)
    const { ensureLoaded, loadReports, loadMore } = useActions(listLogic)
    const { tagFilterAvailable } = useValues(inboxFiltersLogic)
    const { removeReportFromSpace } = useActions(reportSpacesDialogLogic)
    const autoLoadedEmptyPageRef = useRef(false)

    useEffect(() => {
        autoLoadedEmptyPageRef.current = false
        ensureLoaded()
    }, [spaceId, ensureLoaded])

    useEffect(() => {
        if (reports.length > 0) {
            autoLoadedEmptyPageRef.current = false
        } else if (
            isLoaded &&
            hasMore &&
            !reportsResponseLoading &&
            !reportsLoadFailed &&
            !pageLoadFailed &&
            !autoLoadedEmptyPageRef.current
        ) {
            autoLoadedEmptyPageRef.current = true
            loadMore()
        }
    }, [isLoaded, reports.length, hasMore, reportsResponseLoading, reportsLoadFailed, pageLoadFailed, loadMore])

    const sectionKey = spaceReportSectionKey(spaceId)
    let body: JSX.Element

    if ((!isLoaded && !reportsLoadFailed) || (reports.length === 0 && reportsResponseLoading)) {
        body = (
            <div
                className="flex flex-col gap-2"
                aria-busy="true"
                aria-label="Loading reports"
                data-attr="inbox-space-reports-loading"
            >
                {[0, 1, 2, 3].map((row) => (
                    <Skeleton key={row} className="h-16 w-full rounded-md" />
                ))}
            </div>
        )
    } else if (reportsLoadFailed) {
        body = (
            <Empty className="py-12" data-attr="inbox-space-reports-error">
                <EmptyHeader>
                    <EmptyTitle>Reports didn&apos;t load</EmptyTitle>
                    <EmptyDescription>Check your connection and try again.</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        loading={reportsResponseLoading}
                        onClick={() => loadReports()}
                        data-attr="inbox-space-reports-retry"
                    >
                        Try again
                    </Button>
                </EmptyContent>
            </Empty>
        )
    } else if (reports.length === 0 && hasMore && pageLoadFailed) {
        body = (
            <Empty className="py-12" data-attr="inbox-space-reports-page-error">
                <EmptyHeader>
                    <EmptyTitle>More reports didn&apos;t load</EmptyTitle>
                    <EmptyDescription>Check your connection and try again.</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        loading={reportsResponseLoading}
                        onClick={() => loadMore()}
                        data-attr="inbox-space-reports-retry-page"
                    >
                        Try again
                    </Button>
                </EmptyContent>
            </Empty>
        )
    } else if (reports.length === 0 && !hasMore) {
        body = (
            <Empty className="py-12" data-attr="inbox-space-reports-empty">
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <IconList />
                    </EmptyMedia>
                    <EmptyTitle>No reports in this space</EmptyTitle>
                    <EmptyDescription>
                        Reports filed by scouts in this space or added from the Inbox appear here.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={urls.inbox('reports')} />}
                        data-attr="inbox-space-reports-browse-inbox"
                    >
                        Browse Inbox reports
                    </Button>
                </EmptyContent>
            </Empty>
        )
    } else {
        const totalReports = Math.max(count ?? 0, reports.length)
        body = (
            <section className="Today flex flex-col gap-3" aria-label="Space reports" data-attr="inbox-space-reports">
                <div className="flex items-center justify-between gap-2">
                    <Text size="xs" variant="muted" render={<p className="m-0 tabular-nums" />}>
                        <span>{totalReports}</span> <span>{totalReports === 1 ? 'report' : 'reports'}</span>
                    </Text>
                </div>
                {reports.length > 0 && (
                    <ol className="QuillReportRows">
                        {reports.map((report) => (
                            <QuillReportRow
                                key={report.id}
                                report={report}
                                sectionKey={sectionKey}
                                spaceContext={{
                                    spaceId,
                                    backUrl: inboxSpaceUrl(spaceId, 'reports'),
                                    onRemove: () => removeReportFromSpace(spaceId, report),
                                }}
                                timestampField="updated_at"
                                rankingSortField={null}
                                rankingPill={false}
                                personalSort={false}
                                hideOwnClaim={false}
                                showTags={tagFilterAvailable}
                                linkStrips={false}
                            />
                        ))}
                    </ol>
                )}
                {pageLoadFailed && !reportsResponseLoading && (
                    <div className="flex flex-wrap items-center gap-2" data-attr="inbox-space-reports-page-error">
                        <Text size="xs" variant="muted" render={<span />}>
                            Couldn&apos;t load more reports.
                        </Text>
                        <Button
                            size="sm"
                            variant="outline"
                            onClick={() => loadMore()}
                            data-attr="inbox-space-reports-retry-page"
                        >
                            Try again
                        </Button>
                    </div>
                )}
                {hasMore && !pageLoadFailed && (
                    <div className="flex justify-start">
                        <Button
                            variant="outline"
                            loading={reportsResponseLoading}
                            onClick={() => loadMore()}
                            data-attr="inbox-space-reports-load-more"
                        >
                            Load more
                        </Button>
                    </div>
                )}
            </section>
        )
    }

    return (
        <>
            {body}
            <ReportSpacesDialog surface="space_row" />
        </>
    )
}

export function SpaceReportsTab({ spaceId }: SpaceReportsTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    if (!spacesEnabled) {
        return null
    }
    return <SpaceReportsTabContent spaceId={spaceId} />
}
