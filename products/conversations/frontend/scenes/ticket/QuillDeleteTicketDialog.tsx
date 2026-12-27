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

import { DELETE_TICKET_DESCRIPTION, deleteTicketTitle } from './deleteTicketCopy'

export interface QuillDeleteTicketDialogProps {
    ticketNumber: number
    open: boolean
    onOpenChange: (open: boolean) => void
    onDelete: () => void
    deleting: boolean
}

export function QuillDeleteTicketDialog({
    ticketNumber,
    open,
    onOpenChange,
    onDelete,
    deleting,
}: QuillDeleteTicketDialogProps): JSX.Element {
    return (
        // While the delete is in flight, the dialog stays open so its loading state shows.
        <AlertDialog open={open} onOpenChange={(nextOpen) => !deleting && onOpenChange(nextOpen)}>
            <AlertDialogContent>
                <AlertDialogHeader>
                    <AlertDialogTitle>{deleteTicketTitle(ticketNumber)}</AlertDialogTitle>
                    <AlertDialogDescription>{DELETE_TICKET_DESCRIPTION}</AlertDialogDescription>
                </AlertDialogHeader>
                <AlertDialogFooter>
                    <AlertDialogClose render={<Button variant="outline" disabled={deleting} />}>
                        Cancel
                    </AlertDialogClose>
                    <Button
                        variant="destructive-outline"
                        loading={deleting}
                        onClick={onDelete}
                        data-attr="ticket-delete-confirm"
                    >
                        Delete
                    </Button>
                </AlertDialogFooter>
            </AlertDialogContent>
        </AlertDialog>
    )
}
