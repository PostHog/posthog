import { isEmailStep } from './hogflows/steps/email/emailStepVariants'
import type { HogFlow, HogFlowAction } from './hogflows/types'

// The send APIs own these step ids, and the server refuses them in any other workflow.
// Mirrors _RESERVED_STEPS in products/workflows/backend/services/transactional_steps.py.
const RESERVED_STEP_IDS = new Set(['transactional_email', 'transactional_push'])

// A copy is a new workflow, and only the transactional email API makes new transactional email.
function withoutTransactionalCategory(action: HogFlowAction): HogFlowAction {
    const config = action.config as Record<string, unknown> | undefined
    if (!isEmailStep(action) || config?.message_category_type !== 'transactional') {
        return action
    }
    const { message_category_id: _id, message_category_type: _type, ...rest } = config
    return { ...action, config: rest } as HogFlowAction
}

function copiedStepId(id: string): string {
    return RESERVED_STEP_IDS.has(id) ? `${id}_copy` : id
}

export function prepareWorkflowDuplicate(workflow: HogFlow): Partial<HogFlow> {
    const duplicate: Partial<HogFlow> & { origin_product?: unknown } = {
        ...workflow,
        name: `${workflow.name} (copy)`,
        status: 'draft',
        actions: workflow.actions.map((action) => ({
            ...withoutTransactionalCategory(action),
            id: copiedStepId(action.id),
        })),
        edges: workflow.edges?.map((edge) => ({ ...edge, from: copiedStepId(edge.from), to: copiedStepId(edge.to) })),
    }

    delete duplicate.id
    delete duplicate.team_id
    delete duplicate.created_at
    delete duplicate.updated_at
    delete duplicate.origin_product

    return duplicate
}
