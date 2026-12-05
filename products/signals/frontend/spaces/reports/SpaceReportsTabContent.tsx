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
} from '@posthog/quill'

import 'scenes/project-homepage/today/Today.scss'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { inboxFiltersLogic } from '../../inbox/logics/inboxFiltersLogic'
import { reportListLogic } from '../../inbox/logics/reportListLogic'
import type { SpaceId } from '../spaceTypes'
import { spaceReportSectionKey, spaceReportsListLogicProps } from './reportSpaceIds'
import { ReportSpacesDialog } from './ReportSpacesDialog'
import { reportSpacesDialogLogic } from './reportSpacesDialogLogic'
import { SpaceReportsList } from './SpaceReportsList'

export interface SpaceReportsTabContentProps {
    spaceId: SpaceId
}

type SpaceReportsViewState = 'loading' | 'error' | 'page-error' | 'empty' | 'list'

function resolveSpaceReportsViewState(params: {
    isLoaded: boolean
    reportsCount: number
    reportsResponseLoading: boolean
    reportsLoadFailed: boolean
    pageLoadFailed: boolean
    hasMore: boolean
}): SpaceReportsViewState {
    if (params.reportsCount === 0) {
        if (params.reportsResponseLoading) {
            return 'loading'
        }
        if (params.reportsLoadFailed) {
            return 'error'
        }
        if (!params.isLoaded) {
            return 'loading'
        }
        if (!params.hasMore) {
            return 'empty'
        }
        return params.pageLoadFailed ? 'page-error' : 'list'
    }
    if (params.reportsLoadFailed) {
        return 'error'
    }
    return !params.isLoaded ? 'loading' : 'list'
}

export function SpaceReportsTabContent({ spaceId }: SpaceReportsTabContentProps): JSX.Element {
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
    const viewState = resolveSpaceReportsViewState({
        isLoaded,
        reportsCount: reports.length,
        reportsResponseLoading,
        reportsLoadFailed,
        pageLoadFailed,
        hasMore,
    })

    const renderBody = (): JSX.Element => {
        switch (viewState) {
            case 'loading':
                return (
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
            case 'error':
                return (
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
            case 'page-error':
                return (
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
            case 'empty':
                return (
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
            case 'list':
                return (
                    <SpaceReportsList
                        spaceId={spaceId}
                        sectionKey={sectionKey}
                        reports={reports}
                        count={count}
                        tagFilterAvailable={tagFilterAvailable}
                        reportsResponseLoading={reportsResponseLoading}
                        pageLoadFailed={pageLoadFailed}
                        hasMore={hasMore}
                        onRemoveReport={(report) => removeReportFromSpace(spaceId, report)}
                        onLoadMore={() => loadMore()}
                    />
                )
        }
    }

    return (
        <>
            {renderBody()}
            <ReportSpacesDialog surface="space_row" />
        </>
    )
}
