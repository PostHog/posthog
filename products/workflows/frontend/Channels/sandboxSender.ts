import posthog from 'posthog-js'

import { ApiConfig } from 'lib/api'

import { hogFlowsRetrieve, workflowEmailSandboxProvision, workflowEmailSandboxStatus } from '../generated/api'
import type { WorkflowEmailSandboxStatusApi } from '../generated/api.schemas'
import type { HogFlow } from '../Workflows/hogflows/types'

export type SandboxSenderSurface = 'first_run' | 'inserted_step' | 'sender_control' | 'channels'

export function canAdoptSandboxSender(status: WorkflowEmailSandboxStatusApi | null | undefined): boolean {
    return !!status?.adoption_enabled && !status.organization_blocked && !!status.from_address
}

export function isLiveOnSandboxSender(workflow: Pick<HogFlow, 'status' | 'actions'>): boolean {
    return workflow.status === 'active' && (workflow.actions ?? []).some((action) => action.type === 'email_sandbox')
}

export async function fetchStoredWorkflow(id: string): Promise<HogFlow | null> {
    try {
        const stored = (await hogFlowsRetrieve(String(ApiConfig.getCurrentTeamId()), id)) as unknown as HogFlow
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
