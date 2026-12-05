import { useActions, useValues } from 'kea'

import { Empty, EmptyDescription, EmptyHeader, EmptyTitle, Heading, Skeleton, Text } from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import {
    buildOverviewErrorAlert,
    isForbiddenLoadError,
    type NeedsYouEmptyState,
    resolveNeedsYouEmptyState,
} from './overviewHelpers'
import { SpaceOverviewErrorCallout } from './SpaceOverviewErrorCallout'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewNeedsYouList } from './SpaceOverviewNeedsYouList'

interface NeedsYouEmptyCopy {
    dataAttr: string
    className: string
    title: string
    description: string
}

const NEEDS_YOU_EMPTY_COPY: Record<NeedsYouEmptyState, NeedsYouEmptyCopy> = {
    all: {
        dataAttr: 'inbox-space-needs-you-empty',
        className: 'py-8',
        title: 'Nothing needs you right now',
        description: 'Reports waiting on your input and specs proposed by scouts will appear here.',
    },
    reports: {
        dataAttr: 'inbox-space-needs-you-reports-empty',
        className: 'py-6',
        title: 'No reports need you right now',
        description: 'Reports waiting on your input will appear here.',
    },
    specs: {
        dataAttr: 'inbox-space-needs-you-specs-empty',
        className: 'py-6',
        title: 'No proposed specs right now',
        description: 'Specs proposed by scouts will appear here.',
    },
}

function needsYouEmptyCopy(state: NeedsYouEmptyState | null): NeedsYouEmptyCopy | null {
    return state ? NEEDS_YOU_EMPTY_COPY[state] : null
}

export interface SpaceOverviewNeedsYouSectionProps {
    spaceId: SpaceId
}

export function SpaceOverviewNeedsYouSection({ spaceId }: SpaceOverviewNeedsYouSectionProps): JSX.Element {
    const overviewLogic = spaceOverviewLogic({ spaceId })
    const {
        needsYouReports,
        needsYouReportsCount,
        needsYouReportsResponse,
        needsYouReportsResponseLoading,
        needsYouReportsError,
        proposedSpecs,
        proposedSpecsCount,
        proposedSpecsResponse,
        proposedSpecsResponseLoading,
        proposedSpecsError,
        needsYouLoading,
    } = useValues(overviewLogic)
    const { retryNeedsYou, loadNeedsYouReports, loadProposedSpecs } = useActions(overviewLogic)

    const needsYouItemCount = proposedSpecs.length + needsYouReports.length
    const needsYouTotalCount = proposedSpecsCount + needsYouReportsCount
    const reportsFailed = needsYouReportsError !== null
    const specsFailed = proposedSpecsError !== null
    const reportsForbidden = isForbiddenLoadError(needsYouReportsError)
    const specsForbidden = isForbiddenLoadError(proposedSpecsError)
    const needsYouBothFailed = reportsFailed && specsFailed
    const needsYouOneFailed = reportsFailed !== specsFailed

    const specsAlert = buildOverviewErrorAlert(proposedSpecsError, {
        forbiddenText: 'You don’t have access to view proposed specs in this space.',
        retryText: 'Proposed specs didn’t load. Check your connection and try again.',
        onRetry: () => loadProposedSpecs(),
    })
    const reportsAlert = buildOverviewErrorAlert(needsYouReportsError, {
        forbiddenText: 'You don’t have access to view reports in this space.',
        retryText: 'Reports waiting on you didn’t load. Check your connection and try again.',
        onRetry: () => loadNeedsYouReports(),
    })
    const specsCallout = (
        <SpaceOverviewErrorCallout
            dataAttr="inbox-space-needs-you-specs-error"
            description={specsAlert.description}
            onRetry={specsAlert.onRetry}
            retrying={proposedSpecsResponseLoading}
            retryDataAttr="inbox-space-needs-you-specs-retry"
        />
    )
    const reportsCallout = (
        <SpaceOverviewErrorCallout
            dataAttr="inbox-space-needs-you-reports-error"
            description={reportsAlert.description}
            onRetry={reportsAlert.onRetry}
            retrying={needsYouReportsResponseLoading}
            retryDataAttr="inbox-space-needs-you-reports-retry"
        />
    )

    const emptyCopy = needsYouEmptyCopy(
        resolveNeedsYouEmptyState({
            needsYouOneFailed,
            specsFailed,
            reportsFailed,
            hasReportsResponse: needsYouReportsResponse !== null,
            hasSpecsResponse: proposedSpecsResponse !== null,
        })
    )

    const renderBothFailed = (): JSX.Element => {
        if (reportsForbidden === specsForbidden) {
            return (
                <SpaceOverviewErrorCallout
                    dataAttr="inbox-space-needs-you-error"
                    description={
                        reportsForbidden
                            ? 'You don’t have access to view reports or proposed specs in this space.'
                            : 'Couldn’t load items waiting on you. Check your connection and try again.'
                    }
                    onRetry={reportsForbidden ? undefined : retryNeedsYou}
                    retrying={needsYouReportsResponseLoading || proposedSpecsResponseLoading}
                    retryDataAttr="inbox-space-needs-you-retry"
                />
            )
        }
        return (
            <div className="flex flex-col gap-2" data-attr="inbox-space-needs-you-error">
                {specsCallout}
                {reportsCallout}
            </div>
        )
    }

    return (
        <section className="flex flex-col gap-2" aria-labelledby="space-overview-needs-you-heading">
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-baseline gap-2">
                    <Heading size="base" render={<h2 id="space-overview-needs-you-heading" className="m-0" />}>
                        Needs you
                    </Heading>
                    {!needsYouLoading && needsYouTotalCount > 0 && (
                        <Text size="xs" variant="muted" render={<span className="tabular-nums" />}>
                            {needsYouTotalCount}
                        </Text>
                    )}
                </div>
            </div>

            {needsYouLoading ? (
                <div
                    className="flex flex-col gap-2"
                    aria-busy="true"
                    aria-label="Loading items that need you"
                    data-attr="inbox-space-needs-you-loading"
                >
                    <Skeleton className="h-14 w-full rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
            ) : needsYouBothFailed ? (
                renderBothFailed()
            ) : (
                <>
                    {specsFailed && specsCallout}
                    {reportsFailed && reportsCallout}

                    {needsYouItemCount === 0 ? (
                        emptyCopy && (
                            <Empty className={emptyCopy.className} data-attr={emptyCopy.dataAttr}>
                                <EmptyHeader>
                                    <EmptyTitle>{emptyCopy.title}</EmptyTitle>
                                    <EmptyDescription>{emptyCopy.description}</EmptyDescription>
                                </EmptyHeader>
                            </Empty>
                        )
                    ) : (
                        <SpaceOverviewNeedsYouList spaceId={spaceId} />
                    )}
                </>
            )}
        </section>
    )
}
