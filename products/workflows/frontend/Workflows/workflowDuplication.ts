import { isEmailStep } from './hogflows/steps/email/emailStepVariants'
import type { HogFlow, HogFlowAction } from './hogflows/types'

// The send APIs own these step ids, and the server refuses them in any other workflow.
// Mirrors _RESERVED_STEPS in products/workflows/backend/services/transactional_steps.py.
const RESERVED_STEP_IDS = new Set(['transactional_email', 'transactional_push'])

// A copy is a new workflow, and only the transactional email API makes new transactional email.
function withoutTransactionalCategory(action: HogFlowAction): HogFlowAction {
    const config = action.config as Record<string, unknown> | undefined
    const sendsEmail = isEmailStep(action) || (action.type === 'function' && config?.template_id === 'template-email')
    if (!sendsEmail || config?.message_category_type !== 'transactional') {
        return action
    }
    const { message_category_id: _id, message_category_type: _type, ...rest } = config
    return { ...action, config: rest } as HogFlowAction
}

function copiedStepIds(actions: HogFlowAction[]): Map<string, string> {
    const taken = new Set(actions.map((action) => action.id))
    const renamed = new Map<string, string>()
    for (const id of taken) {
        if (RESERVED_STEP_IDS.has(id)) {
            let copy = `${id}_copy`
            for (let n = 2; taken.has(copy); n++) {
                copy = `${id}_copy_${n}`
            }
            taken.add(copy)
            renamed.set(id, copy)
        }
    }
    return renamed
}

export function prepareWorkflowDuplicate(workflow: HogFlow): Partial<HogFlow> {
    const renamed = copiedStepIds(workflow.actions)
    const copiedStepId = (id: string): string => renamed.get(id) ?? id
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
