import posthog from 'posthog-js'

import { ApiConfig } from 'lib/api'

import type { IntegrationType } from '~/types'

import { hogFlowsRetrieve, workflowEmailSandboxProvision, workflowEmailSandboxStatus } from '../generated/api'
import type { EmailSendingSuspensionStatusApi, WorkflowEmailSandboxStatusApi } from '../generated/api.schemas'
import type { HogFlow } from '../Workflows/hogflows/types'

export type SandboxSenderSurface = 'first_run' | 'inserted_step' | 'sender_control' | 'channels' | 'transactional_test'

export function canAdoptSandboxSender(status: WorkflowEmailSandboxStatusApi | null | undefined): boolean {
    return !!status?.adoption_enabled && !status.organization_blocked && !!status.from_address
}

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

export function isLiveOnSandboxSender(workflow: Pick<HogFlow, 'status' | 'actions'>): boolean {
    return workflow.status === 'active' && (workflow.actions ?? []).some((action) => action.type === 'email_sandbox')
}

// The sender checks read the server's copy, because another tab, an agent or the API may have changed the
// steps since this page loaded. Null when it can't be read: the page's own copy may be the stale one, so a
// caller stops rather than check that.
export async function fetchStoredWorkflow(id: string): Promise<HogFlow | null> {
    try {
        const stored = (await hogFlowsRetrieve(String(ApiConfig.getCurrentTeamId()), id)) as unknown as HogFlow
        // A response without steps would read as "no test sender steps" and skip the warning, and one
        // without a stamp would enable with no fence against an edit from another tab.
        const readable =
            Array.isArray(stored?.actions) &&
            stored.actions.every((action) => !!action && typeof action === 'object') &&
            typeof stored.updated_at === 'string' &&
            stored.updated_at !== ''
        return readable ? stored : null
    } catch {
        return null
    }
}

// For a publish preview from a worker that predates `moves_to_sandbox_sender`. The live steps and the status
// can change elsewhere without the editor seeing it, so any test sender step in the draft counts.
export function draftUsesSandboxSender(workflow: Pick<HogFlow, 'draft'>): boolean {
    return (workflow.draft?.actions ?? []).some((a) => a.type === 'email_sandbox')
}

export async function provisionSandboxSender(teamId: string, surface: SandboxSenderSurface): Promise<number> {
    const { integration_id } = await workflowEmailSandboxProvision(teamId)
    // pinned: analytics event name
    posthog.capture('workflows sandbox sender provisioned', { surface })
    return integration_id
}

export async function readySandboxSender(teamId: string, surface: SandboxSenderSurface): Promise<boolean> {
    try {
        const status = await workflowEmailSandboxStatus(teamId)
        if (!canAdoptSandboxSender(status)) {
            return false
        }
        if (status.integration_id === null) {
            await provisionSandboxSender(teamId, surface)
        }
        return true
    } catch {
        return false
    }
}
