import { IconChevronDown, IconEllipsis, IconPencil, IconTrash } from '@posthog/icons'
import {
    Button,
    Card,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    Separator,
    Text,
} from '@posthog/quill'

import type { SpaceGoalApi } from 'products/signals/frontend/generated/api.schemas'

import type { SpaceId } from '../spaceTypes'
import { GoalInsightChart } from './GoalInsightChart'

export interface SpaceGoalCardProps {
    spaceId: SpaceId
    goal: SpaceGoalApi
    index: number
    totalGoals: number
    reorderingGoalId: string | null
    goalsDisabledReason?: string
    onMove: (goalId: string, targetPosition: number) => void
    onEdit: (goal: SpaceGoalApi) => void
    onRemove: (goal: SpaceGoalApi) => void
}

export function SpaceGoalCard({
    spaceId,
    goal,
    index,
    totalGoals,
    reorderingGoalId,
    goalsDisabledReason,
    onMove,
    onEdit,
    onRemove,
}: SpaceGoalCardProps): JSX.Element {
    const isAnyReordering = reorderingGoalId !== null
    const isThisReordering = reorderingGoalId === goal.id
    const canReorder = totalGoals > 1
    const actionDisabledReason = isAnyReordering ? 'Saving order' : goalsDisabledReason

    const moveUpDisabledReason = actionDisabledReason ?? (index === 0 ? 'Already first' : undefined)
    const moveDownDisabledReason = actionDisabledReason ?? (index === totalGoals - 1 ? 'Already last' : undefined)

    return (
        <Card size="sm" className="gap-3 px-4" data-attr="inbox-space-goal-card">
            <div className="flex min-w-0 items-start justify-between gap-2">
                <Text
                    size="sm"
                    weight="medium"
                    render={<p className="m-0 min-w-0 flex-1 whitespace-pre-line break-words text-card-foreground" />}
                    data-attr="inbox-space-goal-text"
                >
                    {goal.text}
                </Text>

                <div className="flex shrink-0 items-center gap-0.5">
                    {canReorder && (
                        <>
                            <Button
                                type="button"
                                size="icon-sm"
                                variant="default"
                                loading={isThisReordering}
                                disabledReason={moveUpDisabledReason}
                                aria-label="Move goal up"
                                tooltip="Move goal up"
                                onClick={() => onMove(goal.id, index - 1)}
                                data-attr="inbox-space-goal-move-up"
                            >
                                <IconChevronDown className="rotate-180" />
                            </Button>
                            <Button
                                type="button"
                                size="icon-sm"
                                variant="default"
                                loading={isThisReordering}
                                disabledReason={moveDownDisabledReason}
                                aria-label="Move goal down"
                                tooltip="Move goal down"
                                onClick={() => onMove(goal.id, index + 1)}
                                data-attr="inbox-space-goal-move-down"
                            >
                                <IconChevronDown />
                            </Button>
                        </>
                    )}

                    <DropdownMenu>
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    type="button"
                                    size="icon-sm"
                                    variant="default"
                                    aria-label="Goal actions"
                                    tooltip="Goal actions"
                                    data-attr="inbox-space-goal-actions"
                                />
                            }
                        >
                            <IconEllipsis />
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                            <DropdownMenuItem
                                onClick={() => onEdit(goal)}
                                disabledReason={actionDisabledReason}
                                data-attr="inbox-space-goal-edit"
                            >
                                <IconPencil />
                                Edit…
                            </DropdownMenuItem>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                                variant="destructive"
                                onClick={() => onRemove(goal)}
                                disabledReason={actionDisabledReason}
                                data-attr="inbox-space-goal-remove"
                            >
                                <IconTrash />
                                Remove
                            </DropdownMenuItem>
                        </DropdownMenuContent>
                    </DropdownMenu>
                </div>
            </div>

            {goal.insight && (
                <>
                    <Separator />
                    <GoalInsightChart spaceId={spaceId} goalId={goal.id} insight={goal.insight} />
                </>
            )}
        </Card>
    )
}
