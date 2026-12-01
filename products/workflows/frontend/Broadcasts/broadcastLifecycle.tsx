import { LemonDialog, lemonToast } from '@posthog/lemon-ui'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'
import { pluralize } from 'lib/utils/strings'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import {
    hogFlowsBatchJobsList,
    hogFlowsBroadcastConversionCandidatesRetrieve,
    hogFlowsConvertToBroadcast,
    hogFlowsDestroy,
    hogFlowsPartialUpdate,
} from 'products/workflows/frontend/generated/api'
import type { BroadcastConversionCandidateApi } from 'products/workflows/frontend/generated/api.schemas'

import type { BroadcastSendErrorAction } from './BroadcastSendErrorBanner'

export interface ManagedBroadcast {
    id: string
    name?: string | null
}

export function createDisabledReason(): string | undefined {
    return getAccessControlDisabledReason(AccessControlResourceType.Workflow, AccessControlLevel.Editor) ?? undefined
}

export function manageDisabledReason(userAccessLevel: string | null | undefined): string | undefined {
    return (
        getAccessControlDisabledReason(
            AccessControlResourceType.Workflow,
            AccessControlLevel.Editor,
            (userAccessLevel as AccessControlLevel | null) ?? undefined
        ) ?? undefined
    )
}

const RUNNING_BATCH_JOB_STATUSES = ['waiting', 'queued', 'active']

export function archiveDisabledReason(batchJobStatuses: (string | null | undefined)[] | null): string | undefined {
    if (batchJobStatuses === null) {
        return 'Checking whether a send is running'
    }
    return batchJobStatuses.some((status) => RUNNING_BATCH_JOB_STATUSES.includes(status ?? ''))
        ? 'This broadcast is sending. Wait for it to finish before archiving it.'
        : undefined
}

export interface BroadcastSummaryAction {
    label: string
    onClick: () => void
    disabledReason: string | undefined
    status?: 'danger'
    'data-attr': string
}

export interface BroadcastSummaryActionsInput {
    userAccessLevel: string | null | undefined
    canMoveToDraft: boolean
    canEditContent: boolean
    isArchived: boolean
    batchJobStatuses: (string | null | undefined)[] | null
    onMoveToDraft: () => void
    onSendAgain: () => void
    onRestore: () => void
    onArchive: () => void
    onDelete: () => void
}

export function summaryActions(input: BroadcastSummaryActionsInput): BroadcastSummaryAction[] {
    const manageReason = manageDisabledReason(input.userAccessLevel)
    const actions: (BroadcastSummaryAction | null)[] = [
        input.canMoveToDraft
            ? {
                  label: 'Stop and edit',
                  onClick: input.onMoveToDraft,
                  disabledReason: manageReason,
                  'data-attr': 'broadcast-move-to-draft',
              }
            : null,
        input.canEditContent
            ? {
                  label: 'Send again as a new broadcast',
                  onClick: input.onSendAgain,
                  disabledReason: createDisabledReason(),
                  'data-attr': 'broadcast-send-again',
              }
            : null,
        input.isArchived
            ? {
                  label: 'Restore as draft',
                  onClick: input.onRestore,
                  disabledReason: manageReason,
                  'data-attr': 'broadcast-restore',
              }
            : {
                  label: 'Archive',
                  status: 'danger',
                  onClick: input.onArchive,
                  disabledReason: manageReason ?? archiveDisabledReason(input.batchJobStatuses),
                  'data-attr': 'broadcast-archive',
              },
        input.isArchived
            ? {
                  label: 'Delete',
                  status: 'danger',
                  onClick: input.onDelete,
                  disabledReason: manageReason,
                  'data-attr': 'broadcast-delete',
              }
            : null,
    ]
    return actions.filter((action): action is BroadcastSummaryAction => action !== null)
}

export interface BroadcastSendErrorActions {
    fixAction: BroadcastSendErrorAction | undefined
    resendAction: BroadcastSendErrorAction | undefined
}

export function sendErrorActions(
    input: Pick<
        BroadcastSummaryActionsInput,
        'userAccessLevel' | 'canMoveToDraft' | 'canEditContent' | 'onMoveToDraft' | 'onSendAgain'
    >
): BroadcastSendErrorActions {
    const sendAgain = (label: string): BroadcastSendErrorAction => ({
        label,
        onClick: input.onSendAgain,
        disabledReason: createDisabledReason(),
    })
    return {
        fixAction: input.canMoveToDraft
            ? {
                  label: 'Stop and edit',
                  onClick: input.onMoveToDraft,
                  disabledReason: manageDisabledReason(input.userAccessLevel),
              }
            : input.canEditContent
              ? sendAgain('Fix and send again')
              : undefined,
        resendAction: input.canEditContent ? sendAgain('Send again') : undefined,
    }
}

function label(broadcast: ManagedBroadcast): string {
    return broadcast.name || 'Untitled broadcast'
}

function errorDetail(error: any): string {
    return error?.detail || error?.message || 'unknown error'
}

export function confirmArchiveBroadcast(projectId: string, broadcast: ManagedBroadcast, onDone: () => void): void {
    LemonDialog.open({
        width: 500,
        title: 'Archive broadcast?',
        description: `"${label(broadcast)}" moves to the archived list and any schedule stops sending. You can restore it later as a draft.`,
        primaryButton: {
            children: 'Archive',
            type: 'primary',
            status: 'danger',
            'data-attr': 'broadcast-archive-confirm',
            onClick: async () => {
                try {
                    const jobs = await hogFlowsBatchJobsList(projectId, broadcast.id)
                    const runningReason = archiveDisabledReason(jobs.map((job) => job.status))
                    if (runningReason) {
                        lemonToast.error(runningReason)
                        return
                    }
                    await hogFlowsPartialUpdate(projectId, broadcast.id, { status: 'archived' })
                    lemonToast.success(`Archived "${label(broadcast)}"`)
                    onDone()
                } catch (error: any) {
                    lemonToast.error(`Couldn't archive the broadcast: ${errorDetail(error)}`)
                }
            },
        },
        secondaryButton: { children: 'Cancel' },
    })
}

export async function restoreBroadcast(
    projectId: string,
    broadcast: ManagedBroadcast,
    onDone: () => void
): Promise<void> {
    try {
        await hogFlowsPartialUpdate(projectId, broadcast.id, { status: 'draft' })
        lemonToast.success(`Restored "${label(broadcast)}" as a draft`)
        onDone()
    } catch (error: any) {
        lemonToast.error(`Couldn't restore the broadcast: ${errorDetail(error)}`)
    }
}

export function confirmDeleteBroadcast(projectId: string, broadcast: ManagedBroadcast, onDone: () => void): void {
    LemonDialog.open({
        width: 500,
        title: 'Delete broadcast?',
        description: `"${label(broadcast)}" and its settings are deleted for good. This can't be undone.`,
        primaryButton: {
            children: 'Delete',
            type: 'primary',
            status: 'danger',
            'data-attr': 'broadcast-delete-confirm',
            onClick: async () => {
                try {
                    await hogFlowsDestroy(projectId, broadcast.id)
                    lemonToast.success(`Deleted "${label(broadcast)}"`)
                    onDone()
                } catch (error: any) {
                    lemonToast.error(`Couldn't delete the broadcast: ${errorDetail(error)}`)
                }
            },
        },
        secondaryButton: { children: 'Cancel' },
    })
}

export function confirmOpenInWorkflowEditor(onConfirm: () => void): void {
    LemonDialog.open({
        width: 500,
        title: 'Open in the workflow editor?',
        description:
            'Add delays, follow-up emails, branches or other steps there. After you add steps, the broadcast shows here read-only and you keep editing it in the workflow editor.',
        primaryButton: {
            children: 'Open workflow editor',
            type: 'primary',
            'data-attr': 'broadcast-open-in-workflow-editor-confirm',
            onClick: onConfirm,
        },
        secondaryButton: { children: 'Cancel' },
    })
}

export type CreateAsBroadcastChoice = 'broadcast' | 'broadcast_and_move' | 'workflow'

export function confirmCreateAsBroadcast(
    others: readonly BroadcastConversionCandidateApi[] = []
): Promise<CreateAsBroadcastChoice | null> {
    const overview =
        'Broadcasts come with an overview built for sends to an audience. Watch deliveries, opens, clicks and conversions come in, and compare them across sends.'
    const keepAsWorkflow = {
        children: 'Keep as workflow',
        'data-attr': 'workflow-create-as-broadcast-decline',
    }
    const hasOthers = others.length > 0
    return new Promise((resolve) => {
        LemonDialog.open({
            width: hasOthers ? 600 : 500,
            title: 'Track this send as a broadcast?',
            description: hasOthers ? (
                <>
                    <p className="mb-2">{overview}</p>
                    <p className="mb-1">
                        Also move {others.length === 1 ? 'this workflow' : `these ${others.length} workflows`} to
                        broadcasts?
                    </p>
                    <ul className="list-disc pl-5 mb-0 max-h-40 overflow-y-auto">
                        {others.map((other) => (
                            <li key={other.id}>{other.name || 'Untitled workflow'}</li>
                        ))}
                    </ul>
                </>
            ) : (
                overview
            ),
            primaryButton: hasOthers
                ? {
                      children: `Create and move ${others.length} more`,
                      type: 'primary',
                      'data-attr': 'workflow-create-as-broadcast-and-move',
                      onClick: () => resolve('broadcast_and_move'),
                  }
                : {
                      children: 'Create broadcast',
                      type: 'primary',
                      'data-attr': 'workflow-create-as-broadcast-confirm',
                      onClick: () => resolve('broadcast'),
                  },
            secondaryButton: hasOthers
                ? {
                      children: 'Create broadcast',
                      'data-attr': 'workflow-create-as-broadcast-confirm',
                      onClick: () => resolve('broadcast'),
                  }
                : { ...keepAsWorkflow, onClick: () => resolve('workflow') },
            tertiaryButton: hasOthers ? { ...keepAsWorkflow, onClick: () => resolve('workflow') } : undefined,
            onAfterClose: () => resolve(null),
        })
    })
}

export async function loadBroadcastConversionCandidates(
    projectId: string
): Promise<readonly BroadcastConversionCandidateApi[]> {
    try {
        return (await hogFlowsBroadcastConversionCandidatesRetrieve(projectId)).results
    } catch {
        return []
    }
}

export async function moveWorkflowsToBroadcasts(projectId: string, workflowIds: string[]): Promise<number> {
    const results = await Promise.allSettled(workflowIds.map((id) => hogFlowsConvertToBroadcast(projectId, id)))
    return results.filter((result) => result.status === 'fulfilled').length
}

export function movedToBroadcastsMessage(requested: number, moved: number): string {
    return moved === requested
        ? `Broadcast saved. ${pluralize(moved, 'other workflow')} moved to broadcasts.`
        : `Broadcast saved. ${requested - moved} of ${requested} other workflows did not move. They stay in the Workflows list.`
}
