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
} from '@posthog/quill'

import { accountDashboardViewLogic } from './accountDashboardViewLogic'

interface AccountViewSyncDialogProps {
    projectId: number
    viewId: string
}

/** Confirms syncing a detached view with its template again, which replaces the view's content. */
export function AccountViewSyncDialog({ projectId, viewId }: AccountViewSyncDialogProps): JSX.Element {
    const logic = accountDashboardViewLogic({ projectId, viewId })
    const { syncConfirmOpen, sourceTemplate } = useValues(logic)
    const { setSyncConfirmOpen, syncWithTemplate } = useActions(logic)

    return (
        <AlertDialog open={syncConfirmOpen} onOpenChange={(open: boolean) => setSyncConfirmOpen(open)}>
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>{`Sync with ${sourceTemplate?.name ?? 'the template'}?`}</AlertDialogTitle>
                    <AlertDialogDescription>
                        This replaces the view's content with the template's. Your changes to this view are lost.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                    <Button
                        variant="destructive-outline"
                        onClick={syncWithTemplate}
                        data-attr="account-view-sync-confirm"
                    >
                        Sync
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
