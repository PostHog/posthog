import type { IntegrationType } from '~/types'

import type { EmailSendingSuspensionStatusApi } from '../generated/api.schemas'

export const TEST_SENDER_SENSITIVE_REASON =
    "The PostHog test sender can't send sensitive emails, because it keeps a copy of each email."

export function offersTestSender(
    integrations: IntegrationType[] | null,
    canAdoptSandbox: boolean,
    suspensionStatus: EmailSendingSuspensionStatusApi | null,
    teamId: number | string | null,
    projectId: number | null
): boolean {
    return (
        integrations !== null &&
        !integrations.some((integration) => integration.kind === 'email' && integration.config?.verified === true) &&
        canAdoptSandbox &&
        suspensionStatus?.email_sending_suspended === false &&
        teamId !== null &&
        String(teamId) === String(projectId)
    )
}
