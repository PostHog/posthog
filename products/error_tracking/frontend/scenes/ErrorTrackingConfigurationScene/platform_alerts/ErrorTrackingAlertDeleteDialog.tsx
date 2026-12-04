import { LemonButton, LemonModal } from '@posthog/lemon-ui'
import {
    AlertDialog,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
} from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertConfigurationApi } from 'products/alerts_platform/frontend/generated/api.schemas'

interface ErrorTrackingAlertDeleteDialogProps {
    alert: PlatformAlertConfigurationApi
    deleting: boolean
    onConfirm: () => void
    onClose: () => void
}

export function ErrorTrackingAlertDeleteDialog({
    alert,
    deleting,
    onConfirm,
    onClose,
}: ErrorTrackingAlertDeleteDialogProps): JSX.Element {
    const quill = useQuillSurface()
    const title = 'Delete this alert?'
    const description = `“${alert.name}” will stop sending notifications. You can’t undo this.`
    const busyReason = deleting ? 'Deleting the alert' : undefined

    if (quill) {
        return (
            <AlertDialog
                open
                onOpenChange={(open, details) => {
                    if (deleting) {
                        details.cancel()
                    } else if (!open) {
                        onClose()
                    }
                }}
            >
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>{title}</AlertDialogTitle>
                        <AlertDialogDescription>{description}</AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <Button variant="outline" onClick={onClose} disabledReason={busyReason}>
                            Cancel
                        </Button>
                        <Button
                            variant="destructive-outline"
                            loading={deleting}
                            onClick={onConfirm}
                            data-attr="error-tracking-platform-alert-confirm-delete"
                        >
                            Delete alert
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        )
    }

    return (
        <LemonModal
            isOpen
            title={title}
            onClose={onClose}
            closable={!deleting}
            footer={
                <>
                    <LemonButton type="secondary" onClick={onClose} disabledReason={busyReason}>
                        Cancel
                    </LemonButton>
                    <LemonButton
                        type="primary"
                        status="danger"
                        loading={deleting}
                        onClick={onConfirm}
                        data-attr="error-tracking-platform-alert-confirm-delete"
                    >
                        Delete alert
                    </LemonButton>
                </>
            }
        >
            {description}
        </LemonModal>
    )
}
