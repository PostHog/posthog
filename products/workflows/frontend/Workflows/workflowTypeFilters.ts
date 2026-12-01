import type { HogFlowAction } from './hogflows/types'
import type { WorkflowTypeFilter } from './workflowsLogic'

const MESSAGING_ACTION_TYPES: string[] = ['function_email', 'function_sms', 'function_push', 'email_sandbox']

export type WorkflowTemplateTypeFilter = 'all' | 'messaging' | 'automation'

export function hasMessagingAction(actions: Pick<HogFlowAction, 'type'>[]): boolean {
    return actions.some((action) => MESSAGING_ACTION_TYPES.includes(action.type))
}

export function matchesTemplateType(
    actions: Pick<HogFlowAction, 'type'>[],
    typeFilter: WorkflowTemplateTypeFilter
): boolean {
    if (typeFilter === 'all') {
        return true
    }
    return hasMessagingAction(actions) === (typeFilter === 'messaging')
}

export function templateTypeForListType(listType: WorkflowTypeFilter): WorkflowTemplateTypeFilter {
    return listType === 'messaging' || listType === 'automation' ? listType : 'all'
}
