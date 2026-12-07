import { useAsyncActions, useValues } from 'kea'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
} from '@posthog/quill'

import type { HogGoalApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'

export function HogGoalAcceptDialog({
    project,
    hog,
    goal,
    onClose,
}: {
    project: number
    hog: string
    goal: HogGoalApi
    onClose: () => void
}): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'goal-accept' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)

    const accept = async (): Promise<void> => {
        if (await run({ kind: 'AcceptGoalBaseline', goal: goal.id })) {
            onClose()
        }
    }

    return (
        <AlertDialog
            open
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>Accept as the new normal?</AlertDialogTitle>
                    <AlertDialogDescription>
                        The Hog stops treating this level as a change and learns a new normal range on its next check.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <div className="HogsGoalDialog__body">
                    <p className="HogsGoalDialog__goal">{goal.text}</p>
                    {error && (
                        <p role="alert" className="HogsGoalDialog__error">
                            {error}
                        </p>
                    )}
                </div>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                    <Button
                        variant="primary"
                        loading={busy}
                        data-attr="hogs-goal-accept-confirm"
                        onClick={() => void accept()}
                    >
                        Accept as the new normal
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
