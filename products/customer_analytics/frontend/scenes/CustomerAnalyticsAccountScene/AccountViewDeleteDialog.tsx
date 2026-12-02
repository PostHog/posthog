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

interface AccountViewDeleteDialogProps {
    projectId: number
    viewId: string
    accountId: string
}

export function AccountViewDeleteDialog({ projectId, viewId, accountId }: AccountViewDeleteDialogProps): JSX.Element {
    const logic = accountDashboardViewLogic({ projectId, viewId })
    const { name, visibility, deleteConfirmOpen, deleting } = useValues(logic)
    const { setDeleteConfirmOpen, deleteView } = useActions(logic)

    return (
        <AlertDialog
            open={deleteConfirmOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !deleting) {
                    setDeleteConfirmOpen(false)
                }
            }}
        >
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>Delete view?</AlertDialogTitle>
                    <AlertDialogDescription>
                        {visibility === 'team'
                            ? `"${name}" is removed for everyone on your team, on every account.`
                            : `"${name}" is removed from every account.`}
                    </AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" />} disabled={deleting}>
                        Cancel
                    </AlertDialogClose>
                    <Button
                        variant="destructive-outline"
                        onClick={() => deleteView(accountId)}
                        loading={deleting}
                        data-attr="account-view-delete-confirm"
                    >
                        Delete
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
