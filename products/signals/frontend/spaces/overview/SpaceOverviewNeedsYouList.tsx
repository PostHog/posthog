import { useActions, useValues } from 'kea'

import { Button, CardGroup } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { buildOverviewErrorAlert } from './overviewHelpers'
import { SpaceOverviewErrorCallout } from './SpaceOverviewErrorCallout'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewReportRow } from './SpaceOverviewReportRow'
import { SpaceOverviewSpecRow } from './SpaceOverviewSpecRow'

export interface SpaceOverviewNeedsYouListProps {
    spaceId: SpaceId
}

export function SpaceOverviewNeedsYouList({ spaceId }: SpaceOverviewNeedsYouListProps): JSX.Element {
    const overviewLogic = spaceOverviewLogic({ spaceId })
    const {
        needsYouReports,
        needsYouReportsLoadMoreError,
        loadingMoreNeedsYouReports,
        hasMoreNeedsYouReports,
        proposedSpecs,
        proposedSpecsLoadMoreError,
        loadingMoreProposedSpecs,
        hasMoreProposedSpecs,
    } = useValues(overviewLogic)
    const { loadMoreNeedsYouReports, loadMoreProposedSpecs } = useActions(overviewLogic)

    const moreSpecsAlert = buildOverviewErrorAlert(proposedSpecsLoadMoreError, {
        forbiddenText: 'You don’t have access to view more proposed specs in this space.',
        retryText: 'Couldn’t load more proposed specs. Check your connection and try again.',
        onRetry: () => loadMoreProposedSpecs(),
    })
    const moreReportsAlert = buildOverviewErrorAlert(needsYouReportsLoadMoreError, {
        forbiddenText: 'You don’t have access to view more reports in this space.',
        retryText: 'Couldn’t load more reports. Check your connection and try again.',
        onRetry: () => loadMoreNeedsYouReports(),
    })
    const showMoreSpecsButton = hasMoreProposedSpecs && proposedSpecsLoadMoreError === null
    const showMoreReportsButton = hasMoreNeedsYouReports && needsYouReportsLoadMoreError === null

    return (
        <div className="flex flex-col gap-2" data-attr="inbox-space-needs-you-list">
            <CardGroup>
                {proposedSpecs.map((spec) => (
                    <SpaceOverviewSpecRow key={`spec-${spec.id}`} spaceId={spaceId} spec={spec} />
                ))}
                {needsYouReports.map((report) => (
                    <SpaceOverviewReportRow
                        key={`report-${report.id}`}
                        spaceId={spaceId}
                        report={report}
                        timestampField="updated_at"
                        section="needs_you_report"
                    />
                ))}
            </CardGroup>

            {proposedSpecsLoadMoreError && (
                <SpaceOverviewErrorCallout
                    dataAttr="inbox-space-needs-you-more-specs-error"
                    description={moreSpecsAlert.description}
                    onRetry={moreSpecsAlert.onRetry}
                    retrying={loadingMoreProposedSpecs}
                    retryDataAttr="inbox-space-needs-you-more-specs-retry"
                />
            )}

            {needsYouReportsLoadMoreError && (
                <SpaceOverviewErrorCallout
                    dataAttr="inbox-space-needs-you-more-reports-error"
                    description={moreReportsAlert.description}
                    onRetry={moreReportsAlert.onRetry}
                    retrying={loadingMoreNeedsYouReports}
                    retryDataAttr="inbox-space-needs-you-more-reports-retry"
                />
            )}

            {(showMoreSpecsButton || showMoreReportsButton) && (
                <div className="flex flex-wrap items-center gap-2">
                    {showMoreSpecsButton && (
                        <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            loading={loadingMoreProposedSpecs}
                            onClick={() => loadMoreProposedSpecs()}
                            data-attr="inbox-space-needs-you-more-specs"
                        >
                            Show more proposed specs
                        </Button>
                    )}
                    {showMoreReportsButton && (
                        <Button
                            type="button"
                            variant="outline"
                            size="sm"
                            loading={loadingMoreNeedsYouReports}
                            onClick={() => loadMoreNeedsYouReports()}
                            data-attr="inbox-space-needs-you-more-reports"
                        >
                            Show more reports
                        </Button>
                    )}
                </div>
            )}
        </div>
    )
}
