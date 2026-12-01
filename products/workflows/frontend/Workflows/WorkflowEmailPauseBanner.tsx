import { useActions, useValues } from 'kea'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { EmailSendingPausedBanner } from './EmailSendingPausedBanner'
import { workflowLogic } from './workflowLogic'

export function WorkflowEmailPauseBanner(): JSX.Element | null {
    const { emailSendingPause, resumeEmailSendingPending, hasUnsavedChanges, workflowUserAccessLevel } =
        useValues(workflowLogic)
    const { resumeEmailSending } = useActions(workflowLogic)

    const accessDisabledReason = getAccessControlDisabledReason(
        AccessControlResourceType.Workflow,
        AccessControlLevel.Editor,
        workflowUserAccessLevel ?? undefined
    )

    return (
        <EmailSendingPausedBanner
            pause={emailSendingPause}
            subject="workflow"
            effect="Its email steps are skipped while it is paused."
            onResume={resumeEmailSending}
            resuming={resumeEmailSendingPending}
            resumeDisabledReason={accessDisabledReason ?? (hasUnsavedChanges ? 'Save your changes first' : undefined)}
        />
    )
}
