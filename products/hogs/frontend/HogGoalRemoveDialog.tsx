import { useAsyncActions, useValues } from 'kea'
import { useState } from 'react'

import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    RadioGroup,
    RadioGroupItem,
} from '@posthog/quill'

import type { HogGoalApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'

export function HogGoalRemoveDialog({
    project,
    hog,
    goal,
    candidates,
    onClose,
}: {
    project: number
    hog: string
    goal: HogGoalApi
    candidates: HogGoalApi[]
    onClose: () => void
}): JSX.Element {
    const commandLogic = hogCommandLogic({ project, hog, intent: 'goal-remove-primary' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [promote, setPromote] = useState<string | null>(null)

    const remove = async (): Promise<void> => {
        if (!promote || busy) {
            return
        }
        if (await run({ kind: 'RemoveGoal', goal: goal.id, promote })) {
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
                    <AlertDialogTitle>Remove the primary goal?</AlertDialogTitle>
                    <AlertDialogDescription>
                        Choose the secondary goal that becomes the primary goal. “{goal.text}” is removed.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <div className="HogsGoalDialog__body">
                    <RadioGroup
                        aria-label="New primary goal"
                        className="HogsGoalDialog__choices"
                        value={promote ?? ''}
                        onValueChange={(next) => setPromote(typeof next === 'string' && next ? next : null)}
                    >
                        {candidates.map((candidate) => (
                            <RadioGroupItem
                                key={candidate.id}
                                value={candidate.id}
                                disabled={busy}
                                data-attr="hogs-goal-remove-promote"
                            >
                                {candidate.text}
                            </RadioGroupItem>
                        ))}
                    </RadioGroup>
                    {error && (
                        <p role="alert" className="HogsGoalDialog__error">
                            {error}
                        </p>
                    )}
                </div>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                    <Button
                        variant="destructive"
                        loading={busy}
                        disabledReason={promote ? undefined : 'Choose the new primary goal'}
                        data-attr="hogs-goal-remove-confirm"
                        onClick={() => void remove()}
                    >
                        Remove goal
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
