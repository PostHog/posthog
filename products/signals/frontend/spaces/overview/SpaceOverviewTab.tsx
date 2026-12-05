import { useActions, useValues } from 'kea'

import { IconArrowRight, IconPlus, IconTarget } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CardGroup,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Heading,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import { spaceLogic } from '../spaceLogic'
import type { SpaceId } from '../spaceTypes'
import { inboxSpaceUrl } from '../spaceUrls'
import { GoalEditorDialog } from './GoalEditorDialog'
import { captureSpaceOverviewItemOpened } from './overviewAnalytics'
import { isForbiddenLoadError, MAX_GOALS_PER_SPACE } from './overviewHelpers'
import { RemoveGoalDialog } from './RemoveGoalDialog'
import { SpaceGoalCard } from './SpaceGoalCard'
import { spaceOverviewLogic } from './spaceOverviewLogic'
import { SpaceOverviewReportRow } from './SpaceOverviewReportRow'
import { SpaceOverviewSpecRow } from './SpaceOverviewSpecRow'

export interface SpaceOverviewTabProps {
    spaceId: SpaceId
}

export function SpaceOverviewTab({ spaceId }: SpaceOverviewTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const currentSpaceLogic = spaceLogic({ spaceId })
    const overviewLogic = spaceOverviewLogic({ spaceId })

    const { space, spaceLoading, spaceResolving, spaceUnavailable } = useValues(currentSpaceLogic)
    const { loadSpace } = useActions(currentSpaceLogic)

    const {
        goals,
        goalsSyncing,
        goalWriteCommittedSinceRefresh,
        goalsRefreshFailure,
        spaceLoadError,
        reorderingGoalId,
        reorderError,
        needsYouReports,
        needsYouReportsCount,
        needsYouReportsResponse,
        needsYouReportsResponseLoading,
        needsYouReportsError,
        needsYouReportsLoadMoreError,
        loadingMoreNeedsYouReports,
        hasMoreNeedsYouReports,
        proposedSpecs,
        proposedSpecsCount,
        proposedSpecsResponse,
        proposedSpecsResponseLoading,
        proposedSpecsError,
        proposedSpecsLoadMoreError,
        loadingMoreProposedSpecs,
        hasMoreProposedSpecs,
        needsYouLoading,
        recentReports,
        recentReportsResponseLoading,
        recentReportsError,
        recentReportsLoading,
    } = useValues(overviewLogic)

    const {
        openAddGoal,
        openEditGoal,
        requestRemoveGoal,
        moveGoal,
        clearReorderError,
        retryGoalsRefresh,
        retryNeedsYou,
        loadNeedsYouReports,
        loadMoreNeedsYouReports,
        loadProposedSpecs,
        loadMoreProposedSpecs,
        loadRecentReports,
    } = useActions(overviewLogic)

    if (!spacesEnabled) {
        return null
    }

    if (spaceUnavailable && !space) {
        const spaceForbidden = isForbiddenLoadError(spaceLoadError)
        return (
            <Empty className="py-10" data-attr="inbox-space-overview-error">
                <EmptyHeader>
                    <EmptyTitle>
                        {spaceForbidden ? 'You don’t have access to this space' : 'Overview didn’t load'}
                    </EmptyTitle>
                    <EmptyDescription>
                        {spaceForbidden
                            ? 'Ask a project admin if you should be able to view it.'
                            : 'Check your connection and try again.'}
                    </EmptyDescription>
                </EmptyHeader>
                {!spaceForbidden && (
                    <EmptyContent>
                        <Button
                            variant="outline"
                            loading={spaceLoading}
                            onClick={() => loadSpace()}
                            data-attr="inbox-space-overview-retry"
                        >
                            Try again
                        </Button>
                    </EmptyContent>
                )}
            </Empty>
        )
    }

    if (spaceResolving || (spaceLoading && !space)) {
        return (
            <div
                className="flex flex-col gap-6"
                aria-busy="true"
                aria-label="Loading space overview"
                data-attr="inbox-space-overview-loading"
            >
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-24 rounded-md" />
                    <Skeleton className="h-24 w-full rounded-md" />
                </div>
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-28 rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
                <div className="flex flex-col gap-2">
                    <Skeleton className="h-5 w-32 rounded-md" />
                    <Skeleton className="h-14 w-full rounded-md" />
                </div>
            </div>
        )
    }

    if (!space) {
        return null
    }

    const goalsAtLimit = goals.length >= MAX_GOALS_PER_SPACE
    const goalsRefreshForbidden = isForbiddenLoadError(goalsRefreshFailure)
    const goalsDisabledReason =
        goalsRefreshFailure !== null
            ? goalsRefreshForbidden
                ? 'You don’t have access to reload this space’s goals'
                : 'Reload goals before making more changes'
            : goalsSyncing
              ? 'Updating goals'
              : undefined

    const needsYouItemCount = proposedSpecs.length + needsYouReports.length
    const needsYouTotalCount = proposedSpecsCount + needsYouReportsCount
    const reportsFailed = needsYouReportsError !== null
    const specsFailed = proposedSpecsError !== null
    const reportsForbidden = isForbiddenLoadError(needsYouReportsError)
    const specsForbidden = isForbiddenLoadError(proposedSpecsError)
    const needsYouBothFailed = reportsFailed && specsFailed
    const needsYouOneFailed = (reportsFailed || specsFailed) && !needsYouBothFailed
    const needsYouRetrying = needsYouReportsResponseLoading || proposedSpecsResponseLoading
    const recentReportsForbidden = isForbiddenLoadError(recentReportsError)

    return (
        <div
            className="@container/space-overview flex flex-col gap-6"
            data-attr="inbox-space-overview"
            data-space-id={spaceId}
        >
            <section className="flex flex-col gap-2" aria-labelledby="space-overview-goals-heading">
                <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-baseline gap-2">
                        <Heading size="base" render={<h2 id="space-overview-goals-heading" className="m-0" />}>
                            Goals
                        </Heading>
                        {goals.length > 0 && (
                            <Text size="xs" variant="muted" render={<span className="tabular-nums" />}>
                                <span>{goals.length}</span>
                                <span>{` of ${MAX_GOALS_PER_SPACE}`}</span>
                            </Text>
                        )}
                    </div>
                    {goals.length > 0 && (
                        <Button
                            type="button"
                            variant="outline"
                            disabledReason={
                                goalsDisabledReason ??
                                (goalsAtLimit
                                    ? `A space holds at most ${MAX_GOALS_PER_SPACE} goals. Remove one first.`
                                    : undefined)
                            }
                            onClick={openAddGoal}
                            data-attr="inbox-space-goals-add"
                        >
                            <IconPlus />
                            Add goal
                        </Button>
                    )}
                </div>

                {goalsRefreshFailure && (
                    <Callout tone="destructive" role="alert" data-attr="inbox-space-goals-refresh-error">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>
                                {goalsRefreshForbidden
                                    ? 'You don’t have access to reload this space’s goals.'
                                    : goalWriteCommittedSinceRefresh
                                      ? 'Your goal change was saved, but the updated goals didn’t load. Reload to see the latest goals.'
                                      : 'Goals didn’t refresh. Check your connection and try again.'}
                            </CalloutDescription>
                        </CalloutContent>
                        {!goalsRefreshForbidden && (
                            <CalloutActions>
                                <Button
                                    type="button"
                                    variant="outline"
                                    size="sm"
                                    loading={spaceLoading}
                                    onClick={retryGoalsRefresh}
                                    data-attr="inbox-space-goals-refresh-retry"
                                >
                                    Try again
                                </Button>
                            </CalloutActions>
                        )}
                    </Callout>
                )}

                {reorderError && (
                    <Callout tone="destructive" role="alert" data-attr="inbox-space-goals-reorder-error">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>{reorderError}</CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                onClick={clearReorderError}
                                data-attr="inbox-space-goals-reorder-error-dismiss"
                            >
                                Dismiss
                            </Button>
                        </CalloutActions>
                    </Callout>
                )}

                {goals.length === 0 ? (
                    <Empty className="py-8" data-attr="inbox-space-goals-empty">
                        <EmptyHeader>
                            <EmptyMedia variant="icon">
                                <IconTarget />
                            </EmptyMedia>
                            <EmptyTitle>No goals yet</EmptyTitle>
                            <EmptyDescription>
                                Add up to {MAX_GOALS_PER_SPACE} goals so scouts know what outcomes matter in this space.
                            </EmptyDescription>
                        </EmptyHeader>
                        <EmptyContent>
                            <Button
                                type="button"
                                variant="outline"
                                disabledReason={goalsDisabledReason}
                                onClick={openAddGoal}
                                data-attr="inbox-space-goals-add-empty"
                            >
                                <IconPlus />
                                Add goal
                            </Button>
                        </EmptyContent>
                    </Empty>
                ) : (
                    <div className="flex flex-col gap-3" data-attr="inbox-space-goals-list">
                        {goals.map((goal, index) => (
                            <SpaceGoalCard
                                key={goal.id}
                                spaceId={spaceId}
                                goal={goal}
                                index={index}
                                totalGoals={goals.length}
                                reorderingGoalId={reorderingGoalId}
                                goalsDisabledReason={goalsDisabledReason}
                                onMove={moveGoal}
                                onEdit={openEditGoal}
                                onRemove={requestRemoveGoal}
                            />
                        ))}
                    </div>
                )}
            </section>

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
                    reportsForbidden && specsForbidden ? (
                        <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-error">
                            <CalloutIcon />
                            <CalloutContent>
                                <CalloutDescription>
                                    You don’t have access to view reports or proposed specs in this space.
                                </CalloutDescription>
                            </CalloutContent>
                        </Callout>
                    ) : !reportsForbidden && !specsForbidden ? (
                        <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-error">
                            <CalloutIcon />
                            <CalloutContent>
                                <CalloutDescription>
                                    Couldn’t load items waiting on you. Check your connection and try again.
                                </CalloutDescription>
                            </CalloutContent>
                            <CalloutActions>
                                <Button
                                    type="button"
                                    variant="outline"
                                    size="sm"
                                    loading={needsYouRetrying}
                                    onClick={retryNeedsYou}
                                    data-attr="inbox-space-needs-you-retry"
                                >
                                    Try again
                                </Button>
                            </CalloutActions>
                        </Callout>
                    ) : (
                        <div className="flex flex-col gap-2" data-attr="inbox-space-needs-you-error">
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-specs-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        {specsForbidden
                                            ? 'You don’t have access to view proposed specs in this space.'
                                            : 'Proposed specs didn’t load. Check your connection and try again.'}
                                    </CalloutDescription>
                                </CalloutContent>
                                {!specsForbidden && (
                                    <CalloutActions>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            loading={proposedSpecsResponseLoading}
                                            onClick={() => loadProposedSpecs()}
                                            data-attr="inbox-space-needs-you-specs-retry"
                                        >
                                            Try again
                                        </Button>
                                    </CalloutActions>
                                )}
                            </Callout>
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-reports-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        {reportsForbidden
                                            ? 'You don’t have access to view reports in this space.'
                                            : 'Reports waiting on you didn’t load. Check your connection and try again.'}
                                    </CalloutDescription>
                                </CalloutContent>
                                {!reportsForbidden && (
                                    <CalloutActions>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            loading={needsYouReportsResponseLoading}
                                            onClick={() => loadNeedsYouReports()}
                                            data-attr="inbox-space-needs-you-reports-retry"
                                        >
                                            Try again
                                        </Button>
                                    </CalloutActions>
                                )}
                            </Callout>
                        </div>
                    )
                ) : (
                    <>
                        {specsFailed && (
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-specs-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        {specsForbidden
                                            ? 'You don’t have access to view proposed specs in this space.'
                                            : 'Proposed specs didn’t load. Check your connection and try again.'}
                                    </CalloutDescription>
                                </CalloutContent>
                                {!specsForbidden && (
                                    <CalloutActions>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            loading={proposedSpecsResponseLoading}
                                            onClick={() => loadProposedSpecs()}
                                            data-attr="inbox-space-needs-you-specs-retry"
                                        >
                                            Try again
                                        </Button>
                                    </CalloutActions>
                                )}
                            </Callout>
                        )}

                        {reportsFailed && (
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-needs-you-reports-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        {reportsForbidden
                                            ? 'You don’t have access to view reports in this space.'
                                            : 'Reports waiting on you didn’t load. Check your connection and try again.'}
                                    </CalloutDescription>
                                </CalloutContent>
                                {!reportsForbidden && (
                                    <CalloutActions>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            loading={needsYouReportsResponseLoading}
                                            onClick={() => loadNeedsYouReports()}
                                            data-attr="inbox-space-needs-you-reports-retry"
                                        >
                                            Try again
                                        </Button>
                                    </CalloutActions>
                                )}
                            </Callout>
                        )}

                        {needsYouItemCount === 0 ? (
                            needsYouOneFailed ? (
                                specsFailed && needsYouReportsResponse !== null ? (
                                    <Empty className="py-6" data-attr="inbox-space-needs-you-reports-empty">
                                        <EmptyHeader>
                                            <EmptyTitle>No reports need you right now</EmptyTitle>
                                            <EmptyDescription>
                                                Reports waiting on your input will appear here.
                                            </EmptyDescription>
                                        </EmptyHeader>
                                    </Empty>
                                ) : reportsFailed && proposedSpecsResponse !== null ? (
                                    <Empty className="py-6" data-attr="inbox-space-needs-you-specs-empty">
                                        <EmptyHeader>
                                            <EmptyTitle>No proposed specs right now</EmptyTitle>
                                            <EmptyDescription>
                                                Specs proposed by scouts will appear here.
                                            </EmptyDescription>
                                        </EmptyHeader>
                                    </Empty>
                                ) : null
                            ) : (
                                <Empty className="py-8" data-attr="inbox-space-needs-you-empty">
                                    <EmptyHeader>
                                        <EmptyTitle>Nothing needs you right now</EmptyTitle>
                                        <EmptyDescription>
                                            Reports waiting on your input and specs proposed by scouts will appear here.
                                        </EmptyDescription>
                                    </EmptyHeader>
                                </Empty>
                            )
                        ) : (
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
                                    <Callout
                                        tone="destructive"
                                        role="alert"
                                        data-attr="inbox-space-needs-you-more-specs-error"
                                    >
                                        <CalloutIcon />
                                        <CalloutContent>
                                            <CalloutDescription>
                                                {isForbiddenLoadError(proposedSpecsLoadMoreError)
                                                    ? 'You don’t have access to view more proposed specs in this space.'
                                                    : 'Couldn’t load more proposed specs. Check your connection and try again.'}
                                            </CalloutDescription>
                                        </CalloutContent>
                                        {!isForbiddenLoadError(proposedSpecsLoadMoreError) && (
                                            <CalloutActions>
                                                <Button
                                                    type="button"
                                                    variant="outline"
                                                    size="sm"
                                                    loading={loadingMoreProposedSpecs}
                                                    onClick={() => loadMoreProposedSpecs()}
                                                    data-attr="inbox-space-needs-you-more-specs-retry"
                                                >
                                                    Try again
                                                </Button>
                                            </CalloutActions>
                                        )}
                                    </Callout>
                                )}

                                {needsYouReportsLoadMoreError && (
                                    <Callout
                                        tone="destructive"
                                        role="alert"
                                        data-attr="inbox-space-needs-you-more-reports-error"
                                    >
                                        <CalloutIcon />
                                        <CalloutContent>
                                            <CalloutDescription>
                                                {isForbiddenLoadError(needsYouReportsLoadMoreError)
                                                    ? 'You don’t have access to view more reports in this space.'
                                                    : 'Couldn’t load more reports. Check your connection and try again.'}
                                            </CalloutDescription>
                                        </CalloutContent>
                                        {!isForbiddenLoadError(needsYouReportsLoadMoreError) && (
                                            <CalloutActions>
                                                <Button
                                                    type="button"
                                                    variant="outline"
                                                    size="sm"
                                                    loading={loadingMoreNeedsYouReports}
                                                    onClick={() => loadMoreNeedsYouReports()}
                                                    data-attr="inbox-space-needs-you-more-reports-retry"
                                                >
                                                    Try again
                                                </Button>
                                            </CalloutActions>
                                        )}
                                    </Callout>
                                )}

                                {((hasMoreProposedSpecs && proposedSpecsLoadMoreError === null) ||
                                    (hasMoreNeedsYouReports && needsYouReportsLoadMoreError === null)) && (
                                    <div className="flex flex-wrap items-center gap-2">
                                        {hasMoreProposedSpecs && proposedSpecsLoadMoreError === null && (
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
                                        {hasMoreNeedsYouReports && needsYouReportsLoadMoreError === null && (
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
                        )}
                    </>
                )}
            </section>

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
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-recent-reports-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        {recentReportsForbidden
                                            ? 'You don’t have access to view reports in this space.'
                                            : 'Recent reports didn’t load. Check your connection and try again.'}
                                    </CalloutDescription>
                                </CalloutContent>
                                {!recentReportsForbidden && (
                                    <CalloutActions>
                                        <Button
                                            type="button"
                                            variant="outline"
                                            size="sm"
                                            loading={recentReportsResponseLoading}
                                            onClick={() => loadRecentReports()}
                                            data-attr="inbox-space-recent-reports-retry"
                                        >
                                            Try again
                                        </Button>
                                    </CalloutActions>
                                )}
                            </Callout>
                        )}
                        {recentReports.length === 0 ? (
                            recentReportsError === null ? (
                                <Empty className="py-8" data-attr="inbox-space-recent-reports-empty">
                                    <EmptyHeader>
                                        <EmptyTitle>No reports in this space yet</EmptyTitle>
                                        <EmptyDescription>
                                            Reports from scouts in this space and reports you add here will appear in
                                            this list.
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

            <GoalEditorDialog spaceId={spaceId} />
            <RemoveGoalDialog spaceId={spaceId} />
        </div>
    )
}
