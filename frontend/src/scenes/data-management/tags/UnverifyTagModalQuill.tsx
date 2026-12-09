import { useActions, useValues } from 'kea'

import {
    AlertDialog,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    FieldError,
} from '@posthog/quill'

import { tagsLogic } from './tagsLogic'

export function UnverifyTagModalQuill(): JSX.Element | null {
    const { tagToUnverify, mutationLoading, mutationError } = useValues(tagsLogic)
    const { closeModals, confirmUnverify } = useActions(tagsLogic)
    if (!tagToUnverify) {
        return null
    }

    return (
        <AlertDialog
            open
            onOpenChange={(open) => {
                if (!open && !mutationLoading) {
                    closeModals()
                }
            }}
        >
            <AlertDialogContent className="ph-no-capture">
                <AlertDialogHeader>
                    <AlertDialogTitle>{`Unverify tag "${tagToUnverify.name}"?`}</AlertDialogTitle>
                    <AlertDialogDescription>
                        PostHog can remove this tag when its last assignment is removed.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                {mutationError && <FieldError>{mutationError}</FieldError>}
                <AlertDialogFooter>
                    <Button
                        variant="outline"
                        onClick={closeModals}
                        disabledReason={mutationLoading ? 'Wait for the change to finish.' : undefined}
                    >
                        Cancel
                    </Button>
                    <Button variant="primary" loading={mutationLoading} onClick={confirmUnverify}>
                        Unverify tag
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
