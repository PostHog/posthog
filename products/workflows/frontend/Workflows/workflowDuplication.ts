import { copiedEmailCategory, currentMessageCategory } from '../OptOuts/messageCategoryOptions'
import { isEmailStep } from './hogflows/steps/email/emailStepVariants'
import type { HogFlow, HogFlowAction } from './hogflows/types'

// The send APIs own these step ids, and the server refuses them in any other workflow.
// Mirrors _RESERVED_STEPS in products/workflows/backend/services/transactional_steps.py.
const RESERVED_STEP_IDS = new Set(['transactional_email', 'transactional_push'])

type CategoryLookup = (categoryId: string) => ReturnType<typeof currentMessageCategory>

// A copy is a new workflow, and only the transactional email API makes new transactional email. So a copied email
// step keeps its category only while that category is marketing. An older step can store a category without its
// type, and someone can change a category's type after a step saved it.
async function withoutTransactionalCategory(action: HogFlowAction, lookup: CategoryLookup): Promise<HogFlowAction> {
    const config = action.config as Record<string, unknown> | undefined
    const sendsEmail = isEmailStep(action) || (action.type === 'function' && config?.template_id === 'template-email')
    if (!sendsEmail || !config || (!config.message_category_id && config.message_category_type !== 'transactional')) {
        return action
    }
    const { message_category_id: categoryId, message_category_type: categoryType, ...rest } = config
    const category = categoryId && categoryType !== 'transactional' ? await lookup(categoryId as string) : null
    const copied = copiedEmailCategory(category?.id, category?.categoryType)
    return {
        ...action,
        config: copied.messageCategoryId
            ? { ...rest, message_category_id: copied.messageCategoryId, message_category_type: 'marketing' }
            : rest,
    } as HogFlowAction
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

export async function prepareWorkflowDuplicate(workflow: HogFlow, projectId: string): Promise<Partial<HogFlow>> {
    const renamed = copiedStepIds(workflow.actions)
    const copiedStepId = (id: string): string => renamed.get(id) ?? id
    const lookups = new Map<string, ReturnType<typeof currentMessageCategory>>()
    const lookup: CategoryLookup = (categoryId) => {
        if (!lookups.has(categoryId)) {
            lookups.set(categoryId, currentMessageCategory(projectId, categoryId))
        }
        return lookups.get(categoryId)!
    }
    const actions = await Promise.all(
        workflow.actions.map(async (action) => ({
            ...(await withoutTransactionalCategory(action, lookup)),
            id: copiedStepId(action.id),
        }))
    )
    const duplicate: Partial<HogFlow> & { origin_product?: unknown } = {
        ...workflow,
        name: `${workflow.name} (copy)`,
        status: 'draft',
        actions,
        edges: workflow.edges?.map((edge) => ({ ...edge, from: copiedStepId(edge.from), to: copiedStepId(edge.to) })),
    }

    delete duplicate.id
    delete duplicate.team_id
    delete duplicate.created_at
    delete duplicate.updated_at
    delete duplicate.origin_product

    return duplicate
}
