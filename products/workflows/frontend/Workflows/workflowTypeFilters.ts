import type { HogFlow, HogFlowAction } from './hogflows/types'
import type { WorkflowTypeFilter } from './workflowsLogic'

// Keep in sync with products/workflows/backend/services/workflow_classification.py, which the list
// API's `type` filter and each row's `kind` use - templates and listed workflows must agree on what
// "Messaging" is.
const MESSAGING_ACTION_TYPES: string[] = ['function_email', 'function_sms', 'function_push', 'email_sandbox']
const MESSAGING_TEMPLATE_IDS: string[] = ['template-email', 'template-twilio', 'template-native-push']

export type WorkflowTemplateTypeFilter = 'all' | 'messaging' | 'automation'

type ClassifiedAction = Pick<HogFlowAction, 'type'> & { config?: unknown }

function sendsMessage(action: ClassifiedAction): boolean {
    if (action.type === 'function') {
        const templateId = (action.config as { template_id?: unknown } | undefined)?.template_id
        return typeof templateId === 'string' && MESSAGING_TEMPLATE_IDS.includes(templateId)
    }
    return MESSAGING_ACTION_TYPES.includes(action.type)
}

function hasMessagingAction(actions: ClassifiedAction[]): boolean {
    return actions.some(sendsMessage)
}

export type WorkflowListTag = 'loop' | 'messaging' | 'automation'

export type WorkflowListRow = Pick<HogFlow, 'kind' | 'origin_product'> & { actions: ClassifiedAction[] }

export function workflowListTag(workflow: WorkflowListRow): WorkflowListTag {
    // An API pod still on the previous release sends no `kind` during a rolling deploy.
    const kind =
        workflow.kind ??
        (workflow.origin_product === 'loops'
            ? 'loop'
            : hasMessagingAction(workflow.actions)
              ? 'messaging'
              : 'automation')
    return kind === 'loop' || kind === 'messaging' ? kind : 'automation'
}

export function matchesTemplateType(actions: ClassifiedAction[], typeFilter: WorkflowTemplateTypeFilter): boolean {
    if (typeFilter === 'all') {
        return true
    }
    return hasMessagingAction(actions) === (typeFilter === 'messaging')
}

/** The template filter that matches a type tab on the workflows list. Loops have no templates, so they show all. */
export function templateTypeForListType(listType: WorkflowTypeFilter): WorkflowTemplateTypeFilter {
    return listType === 'messaging' || listType === 'automation' ? listType : 'all'
}
