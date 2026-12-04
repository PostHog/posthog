import { useActions, useValues } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonModal } from 'lib/lemon-ui/LemonModal'

import { materializationJobsLogic } from './materializationJobsLogic'
import {
    HISTORY_RESET_CONFIRM,
    HISTORY_RESET_TITLE,
    historyResetDescription,
    materializationChangeNotice,
} from './materializationJobUtils'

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
    const notice = materializationChangeNotice(refreshModeChanged, materializationChange, incrementalDraft)

    return (
        <>
            {notice && (
                <div className="text-xs text-secondary" data-attr="materialization-change-notice">
                    {notice}
                </div>
            )}
            <LemonModal
                isOpen={historyResetConfirmOpen}
                onClose={() => !savingMaterialization && closeHistoryResetConfirm()}
                title={HISTORY_RESET_TITLE}
                description={historyResetDescription(historyResetReason)}
                maxWidth="32rem"
                footer={
                    <>
                        <LemonButton
                            type="secondary"
                            disabledReason={savingMaterialization ? 'Saving' : undefined}
                            onClick={closeHistoryResetConfirm}
                        >
                            Cancel
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            status="danger"
                            loading={savingMaterialization}
                            onClick={confirmHistoryReset}
                            data-attr="materialization-history-reset-confirm"
                        >
                            {HISTORY_RESET_CONFIRM}
                        </LemonButton>
                    </>
                }
            />
        </>
    )
}
