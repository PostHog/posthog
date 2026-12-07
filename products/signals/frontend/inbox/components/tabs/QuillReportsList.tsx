import './QuillInboxList.scss'

import { useActions, useValues } from 'kea'
import { ReactNode, Ref } from 'react'

import { Button, Card, CardGroup, Skeleton, Text } from '@posthog/quill'

import 'scenes/project-homepage/today/Today.scss'

import { inboxFiltersLogic } from '../../logics/inboxFiltersLogic'
import type { MergedReportRow } from '../../utils/flatReportList'
import { QuillReportRow, QuillReportRowDisplay } from '../cards/QuillReportRow'
import { QuillInboxBulkSelectionBar } from '../shell/QuillInboxBulkSelectionBar'
import { QuillInboxFilterChips } from '../shell/QuillInboxFilterChips'

export type QuillReportsListState = 'empty-inbox' | 'loading' | 'failed' | 'no-match' | 'rows'

function Group({
    title,
    count,
    rows,
    display,
    firstUnscoredReportId,
}: {
    title: string
    count: number
    rows: MergedReportRow[]
    display: QuillReportRowDisplay
    firstUnscoredReportId: string | null
}): JSX.Element | null {
    if (rows.length === 0) {
        return null
    }
    const firstUnscoredIndex = rows.findIndex(({ report }) => report.id === firstUnscoredReportId)
    const renderRows = (groupRows: MergedReportRow[]): JSX.Element | null =>
        groupRows.length > 0 ? (
            <CardGroup role="list" className="flex flex-col gap-2">
                {groupRows.map(({ report, sectionKey }) => (
                    <QuillReportRow key={report.id} report={report} sectionKey={sectionKey} {...display} />
                ))}
            </CardGroup>
        ) : null

    return (
        <section className="flex flex-col" aria-label={title}>
            <h2 className="QuillInboxGroup__heading">
                <span>{title}</span>
                <span className="QuillInboxGroup__count" translate="no">
                    {count}
                </span>
            </h2>
            {renderRows(firstUnscoredIndex === -1 ? rows : rows.slice(0, firstUnscoredIndex))}
            {firstUnscoredIndex !== -1 && (
                <>
                    <div className="QuillReportRows__divider" data-attr="inbox-report-list-unscored-divider">
                        Not scored yet
                    </div>
                    {renderRows(rows.slice(firstUnscoredIndex))}
                </>
            )}
        </section>
    )
}

function RowsSkeleton({ count }: { count: number }): JSX.Element {
    return (
        <CardGroup className="flex flex-col gap-2" aria-busy aria-label="Loading reports">
            {Array.from({ length: count }, (_, index) => (
                <Card key={index} size="sm" className="rounded-lg px-3 py-2.5">
                    <div className="flex items-start gap-3">
                        <Skeleton className="size-5.5 rounded-md" />
                        <div className="flex flex-1 flex-col gap-2">
                            <Skeleton className="h-4 w-3/5" />
                            <Skeleton className="h-3 w-2/5" />
                        </div>
                    </div>
                </Card>
            ))}
        </CardGroup>
    )
}

/** The Quill view of the Reports tab. `ReportsTab` owns the data and the paging, and this only draws them. */
export function QuillReportsList({
    state,
    forYou,
    others,
    totalCount,
    display,
    firstUnscoredReportIds,
    emptyCopy,
    emptyInbox,
    banners,
    pageLoading,
    someLoadFailed,
    pageLoadFailed,
    hasMore,
    sentinelRef,
    onRetry,
    onRetryPage,
}: {
    state: QuillReportsListState
    /** The rows of the "For you" group. Empty when the list is not grouped. */
    forYou: MergedReportRow[]
    others: MergedReportRow[]
    /** How many reports the selected states hold on the server, loaded or not. Shown only while the list is not grouped. */
    totalCount: number
    display: QuillReportRowDisplay
    /** Under a model sort, each group's first row the model has not scored. A divider marks where those rows start. */
    firstUnscoredReportIds: { forYou: string | null; others: string | null }
    emptyCopy: string
    emptyInbox: ReactNode
    banners: ReactNode
    pageLoading: boolean
    someLoadFailed: boolean
    pageLoadFailed: boolean
    hasMore: boolean
    sentinelRef: Ref<HTMLDivElement>
    onRetry: () => void
    onRetryPage: () => void
}): JSX.Element {
    const { hasActiveFilters } = useValues(inboxFiltersLogic)
    const { clearFilters } = useActions(inboxFiltersLogic)
    const rows = [...forYou, ...others]
    // The server total covers unloaded pages, which can hold more For you reports. Grouped headings count
    // loaded rows, so the two groups share one basis.
    const grouped = forYou.length > 0

    return (
        <div className="Today">
            <div className="QuillInbox QuillInbox--body Today__page flex flex-col gap-6" data-quill>
                <QuillInboxFilterChips />
                {banners}
                {state === 'empty-inbox' && emptyInbox}
                {state === 'loading' && <RowsSkeleton count={4} />}
                {state === 'failed' && (
                    <div className="flex flex-col items-start gap-2 py-6">
                        <Text size="sm" variant="muted" render={<p className="m-0" />}>
                            Couldn't load these reports.
                        </Text>
                        <Button
                            variant="outline"
                            loading={pageLoading}
                            onClick={onRetry}
                            data-attr="inbox-report-list-retry"
                        >
                            Retry
                        </Button>
                    </div>
                )}
                {state === 'no-match' && (
                    <div className="flex flex-col items-start gap-1.5 py-7" data-attr="inbox-report-list-empty">
                        <Text size="base" weight="medium" render={<p className="m-0" />}>
                            {hasActiveFilters ? 'No reports match these filters' : emptyCopy}
                        </Text>
                        {hasActiveFilters && (
                            <Button
                                variant="outline"
                                className="mt-2.5"
                                onClick={() => clearFilters()}
                                data-attr="inbox-report-list-clear-filters"
                            >
                                Clear filters
                            </Button>
                        )}
                    </div>
                )}
                {state === 'rows' && (
                    <div className="flex flex-col gap-7">
                        <Group
                            title="For you"
                            count={forYou.length}
                            rows={forYou}
                            display={display}
                            firstUnscoredReportId={firstUnscoredReportIds.forYou}
                        />
                        <Group
                            title={grouped ? 'All other reports' : 'Reports'}
                            count={grouped ? others.length : Math.max(totalCount, others.length)}
                            rows={others}
                            display={display}
                            firstUnscoredReportId={firstUnscoredReportIds.others}
                        />
                        {pageLoading && <RowsSkeleton count={2} />}
                        {someLoadFailed && (
                            <div className="flex items-center gap-2">
                                <Text size="sm" variant="muted" render={<p className="m-0" />}>
                                    Couldn't load some of the reports.
                                </Text>
                                <Button
                                    size="sm"
                                    variant="outline"
                                    loading={pageLoading}
                                    onClick={onRetry}
                                    data-attr="inbox-report-list-retry"
                                >
                                    Retry
                                </Button>
                            </div>
                        )}
                        {!pageLoading && pageLoadFailed && (
                            <div className="flex items-center gap-2">
                                <Text size="sm" variant="muted" render={<p className="m-0" />}>
                                    Couldn't load more reports.
                                </Text>
                                <Button
                                    size="sm"
                                    variant="outline"
                                    onClick={onRetryPage}
                                    data-attr="inbox-report-list-retry-page"
                                >
                                    Retry
                                </Button>
                            </div>
                        )}
                        {hasMore && <div ref={sentinelRef} className="h-1" aria-hidden />}
                    </div>
                )}
                <QuillInboxBulkSelectionBar reports={rows.map(({ report }) => report)} />
            </div>
        </div>
    )
}
