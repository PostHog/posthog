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
    Text,
} from '@posthog/quill'

import { materializationJobsLogic } from './materializationJobsLogic'
import {
    HISTORY_RESET_CONFIRM,
    HISTORY_RESET_TITLE,
    historyResetDescription,
    materializationChangeNotice,
} from './materializationJobUtils'

/** Quill counterpart of MaterializationChangeNotice, for the today-rail-nav model page. */
export function QuillMaterializationChangeNotice({ viewId }: { viewId: string }): JSX.Element {
    const logic = materializationJobsLogic({ viewId, kind: 'view' })
    const {
        materializationChange,
        refreshModeChanged,
        incrementalDraft,
        historyResetConfirmOpen,
        historyResetReason,
        savingMaterialization,
    } = useValues(logic)
    const { closeHistoryResetConfirm, confirmHistoryReset } = useActions(logic)
    const notice = materializationChangeNotice(refreshModeChanged, materializationChange, incrementalDraft)

    return (
        <>
            {notice && (
                <Text size="xs" variant="muted" className="m-0" data-attr="materialization-change-notice">
                    {notice}
                </Text>
            )}
            <AlertDialog
                open={historyResetConfirmOpen}
                onOpenChange={(open: boolean) => !open && !savingMaterialization && closeHistoryResetConfirm()}
            >
                <AlertDialogContent data-attr="materialization-history-reset-dialog">
                    <AlertDialogHeader>
                        <AlertDialogTitle>{HISTORY_RESET_TITLE}</AlertDialogTitle>
                        <AlertDialogDescription>{historyResetDescription(historyResetReason)}</AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" disabled={savingMaterialization} />}>
                            Cancel
                        </AlertDialogClose>
                        <Button
                            variant="destructive-outline"
                            loading={savingMaterialization}
                            onClick={confirmHistoryReset}
                            data-attr="materialization-history-reset-confirm"
                        >
                            {HISTORY_RESET_CONFIRM}
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </>
    )
}
