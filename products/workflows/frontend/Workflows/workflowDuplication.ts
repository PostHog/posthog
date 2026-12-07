import type { HogFlow, HogFlowAction } from './hogflows/types'

// A copy is a new workflow, and only the transactional email API makes new transactional email.
function withoutTransactionalCategory(action: HogFlowAction): HogFlowAction {
    const config = action.config as Record<string, unknown> | undefined
    if (config?.message_category_type !== 'transactional') {
        return action
    }
    const { message_category_id: _id, message_category_type: _type, ...rest } = config
    return { ...action, config: rest } as HogFlowAction
}

export function prepareWorkflowDuplicate(workflow: HogFlow): Partial<HogFlow> {
    const duplicate: Partial<HogFlow> & { origin_product?: unknown } = {
        ...workflow,
        name: `${workflow.name} (copy)`,
        status: 'draft',
        actions: workflow.actions.map(withoutTransactionalCategory),
    }

    delete duplicate.id
    delete duplicate.team_id
    delete duplicate.created_at
    delete duplicate.updated_at
    delete duplicate.origin_product

    return duplicate
}
