import { useActions, useValues } from 'kea'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
} from '@posthog/quill'

import type { SpaceId } from '../spaceTypes'
import { spaceOverviewLogic } from './spaceOverviewLogic'

export interface RemoveGoalDialogProps {
    spaceId: SpaceId
}

export function RemoveGoalDialog({ spaceId }: RemoveGoalDialogProps): JSX.Element {
    const logic = spaceOverviewLogic({ spaceId })
    const { goalPendingRemoval, deletingGoal, removeGoalError } = useValues(logic)
    const { cancelRemoveGoal, confirmRemoveGoal } = useActions(logic)

    return (
        <AlertDialog
            open={goalPendingRemoval !== null}
            onOpenChange={(open: boolean) => {
                if (!open && !deletingGoal) {
                    cancelRemoveGoal()
                }
            }}
        >
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>Remove goal</AlertDialogTitle>
                    <AlertDialogDescription>
                        Remove this goal from the space? Any linked insight stays untouched in PostHog.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                {removeGoalError && (
                    <Callout tone="destructive" role="alert" data-attr="inbox-space-goal-remove-error">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>{removeGoalError}</CalloutDescription>
                        </CalloutContent>
                    </Callout>
                )}
                <AlertDialogFooter>
                    <AlertDialogClose
                        render={
                            <Button
                                type="button"
                                variant="outline"
                                disabledReason={deletingGoal ? 'Removing goal' : undefined}
                                data-attr="inbox-space-goal-remove-cancel"
                            />
                        }
                    >
                        Cancel
                    </AlertDialogClose>
                    <Button
                        type="button"
                        variant="destructive-outline"
                        loading={deletingGoal}
                        onClick={confirmRemoveGoal}
                        data-attr="inbox-space-goal-remove-confirm"
                    >
                        Remove goal
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
