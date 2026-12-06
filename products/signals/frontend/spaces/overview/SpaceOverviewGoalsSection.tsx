import { useActions, useValues } from 'kea'

import { IconPlus, IconTarget } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Heading,
    Text,
} from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { isForbiddenLoadError, MAX_GOALS_PER_SPACE, type OverviewLoadError } from './overviewHelpers'
import { SpaceGoalCard } from './SpaceGoalCard'
import { SpaceOverviewErrorCallout } from './SpaceOverviewErrorCallout'
import { spaceOverviewLogic } from './spaceOverviewLogic'

export interface SpaceOverviewGoalsSectionProps {
    spaceId: SpaceId
    spaceLoading: boolean
}

function resolveGoalsDisabledReason(
    goalsRefreshFailure: OverviewLoadError | null,
    goalsSyncing: boolean
): string | undefined {
    if (goalsRefreshFailure !== null) {
        return isForbiddenLoadError(goalsRefreshFailure)
            ? 'You don’t have access to reload this space’s goals'
            : 'Reload goals before making more changes'
    }
    return goalsSyncing ? 'Updating goals' : undefined
}

function goalsRefreshFailureDescription(
    goalsRefreshForbidden: boolean,
    goalWriteCommittedSinceRefresh: boolean
): string {
    if (goalsRefreshForbidden) {
        return 'You don’t have access to reload this space’s goals.'
    }
    return goalWriteCommittedSinceRefresh
        ? 'Your goal change was saved, but the updated goals didn’t load. Reload to see the latest goals.'
        : 'Goals didn’t refresh. Check your connection and try again.'
}

export function SpaceOverviewGoalsSection({ spaceId, spaceLoading }: SpaceOverviewGoalsSectionProps): JSX.Element {
    const overviewLogic = spaceOverviewLogic({ spaceId })
    const { goals, goalsSyncing, goalWriteCommittedSinceRefresh, goalsRefreshFailure, reorderingGoalId, reorderError } =
        useValues(overviewLogic)
    const { openAddGoal, openEditGoal, requestRemoveGoal, moveGoal, clearReorderError, retryGoalsRefresh } =
        useActions(overviewLogic)

    const goalsAtLimit = goals.length >= MAX_GOALS_PER_SPACE
    const goalsRefreshForbidden = isForbiddenLoadError(goalsRefreshFailure)
    const goalsDisabledReason = resolveGoalsDisabledReason(goalsRefreshFailure, goalsSyncing)
    const addGoalDisabledReason =
        goalsDisabledReason ??
        (goalsAtLimit ? `A space holds at most ${MAX_GOALS_PER_SPACE} goals. Remove one first.` : undefined)

    return (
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
                        disabledReason={addGoalDisabledReason}
                        onClick={openAddGoal}
                        data-attr="inbox-space-goals-add"
                    >
                        <IconPlus />
                        Add goal
                    </Button>
                )}
            </div>

            {goalsRefreshFailure && (
                <SpaceOverviewErrorCallout
                    dataAttr="inbox-space-goals-refresh-error"
                    description={goalsRefreshFailureDescription(goalsRefreshForbidden, goalWriteCommittedSinceRefresh)}
                    onRetry={goalsRefreshForbidden ? undefined : retryGoalsRefresh}
                    retrying={spaceLoading}
                    retryDataAttr="inbox-space-goals-refresh-retry"
                />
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
    )
}
