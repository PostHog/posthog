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

const HISTORY_LOSS = "The history recorded so far can't be recreated from the source and will be deleted."

/** What saving the pending materialization settings does to the stored table, as the server decides it. */
export function MaterializationChangeNotice({ viewId }: { viewId: string }): JSX.Element {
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

    let notice: string | null = null
    if (refreshModeChanged && materializationChange) {
        if (materializationChange.history_reset_required) {
            notice = `Saving deletes this model's history. ${materializationChange.history_reset_reason ?? ''}`
        } else if (materializationChange.rebuilds) {
            notice = 'The next run rebuilds the whole table from the source. After that, runs update only new rows.'
        } else if (incrementalDraft.enabled) {
            notice = 'The new lookback applies from the next run.'
        }
    }

    return (
        <>
            {notice && (
                <Text size="xs" variant="muted" className="m-0" data-attr="materialization-change-notice">
                    {notice.trim()}
                </Text>
            )}
            <AlertDialog
                open={historyResetConfirmOpen}
                onOpenChange={(open: boolean) => !open && !savingMaterialization && closeHistoryResetConfirm()}
            >
                <AlertDialogContent data-attr="materialization-history-reset-dialog">
                    <AlertDialogHeader>
                        <AlertDialogTitle>Delete this model's history?</AlertDialogTitle>
                        <AlertDialogDescription>
                            {historyResetReason ? `${historyResetReason} ${HISTORY_LOSS}` : HISTORY_LOSS}
                        </AlertDialogDescription>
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
                            Delete history and rebuild
                        </Button>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
        </>
    )
}
