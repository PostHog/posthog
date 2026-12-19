import { useActions, useValues } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { teamLogic } from 'scenes/teamLogic'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { ErrorTrackingAlertDeleteDialog } from './ErrorTrackingAlertDeleteDialog'
import { ErrorTrackingAlertEditor } from './ErrorTrackingAlertEditor'
import { ErrorTrackingAlertsList } from './ErrorTrackingAlertsList'
import { errorTrackingPlatformAlertsLogic } from './errorTrackingPlatformAlertsLogic'
import { QuillErrorTrackingAlertEditor } from './QuillErrorTrackingAlertEditor'
import { QuillErrorTrackingAlertsList } from './QuillErrorTrackingAlertsList'

export function ErrorTrackingPlatformAlerts(): JSX.Element | null {
    const { currentTeamId } = useValues(teamLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    if (!currentTeamId || !featureFlags[FEATURE_FLAGS.PLATFORM_ALERTS_SOURCE_ERROR_TRACKING]) {
        return null
    }
    return (
        <ErrorTrackingPlatformAlertsContent
            key={currentTeamId}
            projectId={String(currentTeamId)}
            showHistory={!!featureFlags[FEATURE_FLAGS.PLATFORM_ALERTS]}
        />
    )
}

function ErrorTrackingPlatformAlertsContent({
    projectId,
    showHistory,
}: {
    projectId: string
    showHistory: boolean
}): JSX.Element {
    const logic = errorTrackingPlatformAlertsLogic({ projectId })
    const { modal, updatingIds } = useValues(logic)
    const { closeModal, deleteAlert } = useActions(logic)
    const quill = useQuillSurface()
    const disabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.ErrorTracking,
        AccessControlLevel.Editor
    )

    const List = quill ? QuillErrorTrackingAlertsList : ErrorTrackingAlertsList
    const Editor = quill ? QuillErrorTrackingAlertEditor : ErrorTrackingAlertEditor

    return (
        <>
            <div {...(modal ? { inert: '' } : {})}>
                <List projectId={projectId} editDisabledReason={disabledReason} showHistory={showHistory} />
            </div>
            {modal?.kind === 'editor' && !disabledReason && (
                <Editor key={projectId} projectId={projectId} alert={modal.alert} onClose={closeModal} />
            )}
            {modal?.kind === 'delete' && !disabledReason && (
                <ErrorTrackingAlertDeleteDialog
                    alert={modal.alert}
                    deleting={updatingIds.has(modal.alert.id)}
                    onConfirm={() => deleteAlert(modal.alert)}
                    onClose={closeModal}
                />
            )}
        </>
    )
}
