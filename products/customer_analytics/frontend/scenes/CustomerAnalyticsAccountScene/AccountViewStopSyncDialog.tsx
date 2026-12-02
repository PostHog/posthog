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

interface AccountViewStopSyncDialogProps {
    projectId: number
    viewId: string
}

/** Asks before the first content edit detaches a synced view from its template. */
export function AccountViewStopSyncDialog({ projectId, viewId }: AccountViewStopSyncDialogProps): JSX.Element {
    const logic = accountDashboardViewLogic({ projectId, viewId })
    const { pendingEdit, sourceTemplate } = useValues(logic)
    const { clearPendingEdit, confirmPendingEdit } = useActions(logic)

    return (
        <AlertDialog
            open={!!pendingEdit}
            onOpenChange={(open: boolean) => {
                if (!open) {
                    clearPendingEdit()
                }
            }}
        >
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>{`Stop syncing with ${sourceTemplate?.name ?? 'the template'}?`}</AlertDialogTitle>
                    <AlertDialogDescription>
                        Your view keeps its current content and stops getting changes from the template.
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                    <Button variant="primary" onClick={confirmPendingEdit} data-attr="account-view-stop-sync-confirm">
                        Edit anyway
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
