import { Button, Text } from '@posthog/quill'

import { QuillReportRow } from '../../inbox/components/cards/QuillReportRow'
import type { ReportListSectionKey } from '../../inbox/logics/reportListLogic'
import type { SignalReport } from '../../inbox/types'
import type { SpaceId } from '../spaceTypes'
import { inboxSpaceUrl } from '../spaceUrls'

export interface SpaceReportsListProps {
    spaceId: SpaceId
    sectionKey: ReportListSectionKey
    reports: SignalReport[]
    count: number | null
    tagFilterAvailable: boolean
    reportsResponseLoading: boolean
    pageLoadFailed: boolean
    hasMore: boolean
    onRemoveReport: (report: SignalReport) => void
    onLoadMore: () => void
}

export function SpaceReportsList({
    spaceId,
    sectionKey,
    reports,
    count,
    tagFilterAvailable,
    reportsResponseLoading,
    pageLoadFailed,
    hasMore,
    onRemoveReport,
    onLoadMore,
}: SpaceReportsListProps): JSX.Element {
    const totalReports = Math.max(count ?? 0, reports.length)

    return (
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
                                onRemove: () => onRemoveReport(report),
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
                    <Button size="sm" variant="outline" onClick={onLoadMore} data-attr="inbox-space-reports-retry-page">
                        Try again
                    </Button>
                </div>
            )}
            {hasMore && !pageLoadFailed && (
                <div className="flex justify-start">
                    <Button
                        variant="outline"
                        loading={reportsResponseLoading}
                        onClick={onLoadMore}
                        data-attr="inbox-space-reports-load-more"
                    >
                        Load more
                    </Button>
                </div>
            )}
        </section>
    )
}
