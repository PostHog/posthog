import { redactSecretHogFunctionInputs } from 'scenes/hog-functions/hog-function-utils'
import type { AiFirstSuggestion } from 'scenes/max/aiFirstCreate/AiFirstCreateScene'

import { AttachedContextItem } from '~/layout/ai/attachedContext'
import { CyclotronJobInputSchemaType, CyclotronJobInputType, HogFunctionTemplateType } from '~/types'

import { isEmailStep } from './hogflows/steps/email/emailStepVariants'
import { isFunctionAction, isTriggerFunction } from './hogflows/steps/types'
import type { HogFlow } from './hogflows/types'

const SKILL_DISMISS_GROUP = 'workflow-scene-skill'
const EDITOR_STATE_DISMISS_GROUP = 'workflow-scene-state'
const NEW_WORKFLOW_DISMISS_GROUP = 'new-workflow-composer'

const BUILDING_WORKFLOWS_SKILL = 'building-workflows'
const DESIGNING_EMAIL_TEMPLATES_SKILL = 'designing-email-templates'

const TOOLING_CONTEXT_ITEM: AttachedContextItem = {
    type: 'instructions',
    hidden: true,
    dismissGroup: SKILL_DISMISS_GROUP,
    value:
        `Load the ${BUILDING_WORKFLOWS_SKILL} skill before your ` +
        'first tool call; it covers the action/edge graph schema and the patch workflow. Act through the ' +
        'workflows MCP tools (the exec `workflows-*` commands: workflows-get, workflows-patch-graph, ' +
        'workflows-update, workflows-test-run, workflows-publish, workflows-logs, and the rest). Do not search ' +
        'for tools; use the exec `info <tool>` command when you need a full input schema.',
}

const PREAMBLE_CONTEXT_ITEM: AttachedContextItem = {
    ...TOOLING_CONTEXT_ITEM,
    value: `The user has the PostHog workflow editor open. ${TOOLING_CONTEXT_ITEM.value}`,
}

const EDITOR_STATE_CONTEXT_ITEM: AttachedContextItem = {
    type: 'instructions',
    hidden: true,
    dismissGroup: EDITOR_STATE_DISMISS_GROUP,
    value:
        'The hog_flow_editor_state item is the current, possibly unsaved editor state of the workflow the user ' +
        'has open - prefer it over a fetched definition when reading. Use workflows-get only when you need the ' +
        'persisted state. Oversized email designs may be elided from this state; read them with workflows-get, ' +
        'or workflows-get-email-template for library templates.',
}

const SKILL_CHIP_CONTEXT_ITEM: AttachedContextItem = {
    type: 'skill',
    key: BUILDING_WORKFLOWS_SKILL,
    label: 'Building workflows skill',
    dismissGroup: SKILL_DISMISS_GROUP,
}

export const WORKFLOW_AGENT_HEADLINES: string[] = [
    'How can I help with this workflow?',
    'What should this workflow do?',
]

export const EMAIL_EDITOR_AGENT_HEADLINES: string[] = ['How should this email look?']

export const NEW_WORKFLOW_AGENT_HEADLINES: string[] = ['What workflow would you like to build today?']

export const NEW_WORKFLOW_SUGGESTIONS: AiFirstSuggestion[] = [
    {
        title: 'Improve my conversion',
        description: 'Look at the funnel and draft a campaign for the biggest drop-off',
        prompt: 'Look at my conversion funnel and draft a campaign to improve the biggest drop-off',
    },
    {
        title: 'Welcome new signups',
        description: 'A short email sequence over the first week',
        prompt: 'Send a welcome email sequence to new signups over their first week',
    },
    {
        title: 'Alert on new support tickets',
        description: 'Post to Slack when a ticket comes in',
        prompt: 'Notify the team in Slack when a new support ticket comes in',
    },
    {
        title: 'Recover abandoned checkouts',
        description: 'Email people who start checkout but never finish',
        prompt: 'Email people who start checkout but do not complete a purchase, and stop once they buy',
    },
    {
        title: 'Win back inactive users',
        description: 'Reach out after 30 days of silence',
        prompt: 'Re-engage users who have been inactive for 30 days',
    },
    {
        title: 'Triage support tickets with AI',
        description: 'Investigate each new ticket and save the findings to it',
        prompt: 'When a support ticket comes in, have an AI agent investigate the customer in PostHog, tag the ticket with a category, set a priority, and save its findings and a suggested reply as a private note on the ticket',
    },
    {
        title: 'Send a weekly AI report',
        description: 'Summarize my key metrics in Slack every week',
        prompt: 'Every Monday morning, have an AI agent summarize my key metrics and errors from the past week and post the report to Slack',
    },
    {
        title: 'Triage alerts from Slack',
        description: 'Investigate each new alert and reply with findings in the thread',
        prompt: 'When an alert is posted in my Slack alerts channel, start an AI investigation and reply with the findings in the thread',
    },
]

const DRAFT_FIRST_CONTEXT_ITEM: AttachedContextItem = {
    type: 'instructions',
    hidden: true,
    dismissGroup: NEW_WORKFLOW_DISMISS_GROUP,
    value:
        'The user is starting a new workflow from a description. Work draft-first:\n' +
        `1. Load the ${DESIGNING_EMAIL_TEMPLATES_SKILL} skill.\n` +
        '2. Make workflows-create your first workflows tool call; questions wait until the draft exists. Keep it ' +
        'minimal: the trigger plus each step as a placeholder. Each email step gets a placeholder subject, a ' +
        "plain-text text, and a design copied from the skill reference's minimal example. Leave html out: step 4 " +
        'renders it from the design. Done when the draft exists; the editor opens it at once.\n' +
        '3. Fill in the details with workflows-patch-graph.\n' +
        '4. Fill each email with one workflows-patch-action-email call: block operations for the content, plus an ' +
        'email_patch with the real subject and a matching text. Done when no email holds placeholder copy.\n' +
        '5. Test the workflow and leave it disabled.',
}

export function buildNewWorkflowComposerContext(): AttachedContextItem[] {
    return [
        { ...TOOLING_CONTEXT_ITEM, dismissGroup: NEW_WORKFLOW_DISMISS_GROUP },
        { ...SKILL_CHIP_CONTEXT_ITEM, dismissGroup: NEW_WORKFLOW_DISMISS_GROUP, dismissible: false },
        DRAFT_FIRST_CONTEXT_ITEM,
    ]
}

const EMAIL_EDITING_DISMISS_GROUP = 'workflow-scene-email-editing'

const SAFE_ACTION_ID = /^[A-Za-z0-9_-]{1,128}$/

function findEmailAction(workflow: HogFlow | null, actionId: string | null): HogFlow['actions'][number] | null {
    if (!actionId || !SAFE_ACTION_ID.test(actionId)) {
        return null
    }
    const action = workflow?.actions?.find((a) => a.id === actionId)
    return action && isEmailStep(action) ? action : null
}

export function isEditingEmailAction(workflow: HogFlow | null, searchParams: Record<string, any>): boolean {
    return searchParams.editor === 'email' && !!findEmailAction(workflow, (searchParams.node as string) ?? null)
}

function buildEmailEditingContextItems(): AttachedContextItem[] {
    return [
        {
            type: 'instructions',
            hidden: true,
            dismissGroup: EMAIL_EDITING_DISMISS_GROUP,
            value:
                `The user has the email editor open. The hog_flow_editor_state item's ` +
                `editing_email_action_id field names the open action; the latest editor state wins over ` +
                `anything earlier in the conversation. Requests about "this email" mean that action's ` +
                `config.inputs.email.value. For content and layout changes prefer ` +
                `workflows-patch-action-email with design operations targeting that action; use ` +
                `workflows-patch-graph with update_action on it for other fields. An email_sandbox step sends ` +
                `from the PostHog test sender to verified members of the organization only, so it takes no ` +
                `from, replyTo, cc or bcc; switch a step's sender with workflows-patch-action-email's sender ` +
                `field. The open editor reloads external edits live, so the user sees applied changes immediately.`,
        },
        {
            type: 'skill',
            key: DESIGNING_EMAIL_TEMPLATES_SKILL,
            label: 'Designing email templates skill',
            dismissGroup: EMAIL_EDITING_DISMISS_GROUP,
        },
        {
            type: 'instructions',
            hidden: true,
            dismissGroup: EMAIL_EDITING_DISMISS_GROUP,
            value:
                `Load the ${DESIGNING_EMAIL_TEMPLATES_SKILL} skill for the email design JSON schema and the design ` +
                `guidelines. The template library is served by the exec workflows-*-email-template commands ` +
                `(workflows-list-email-templates, workflows-get-email-template, workflows-create-email-template, ` +
                `workflows-patch-email-template, workflows-update-email-template, workflows-show-email-template).`,
        },
    ]
}

function redactInputsRecord(
    inputs: Record<string, CyclotronJobInputType>,
    inputsSchema: CyclotronJobInputSchemaType[] | undefined
): Record<string, CyclotronJobInputType> {
    if (!inputsSchema) {
        return Object.fromEntries(
            Object.entries(inputs).map(([key, entry]) => [
                key,
                entry ? { ...entry, value: '[redacted]', bytecode: undefined } : entry,
            ])
        )
    }
    const redacted = redactSecretHogFunctionInputs(inputs, inputsSchema)
    return Object.fromEntries(
        Object.entries(redacted).map(([key, entry]) =>
            entry?.value === '[secret]' && inputs[key]?.value !== '[secret]'
                ? [key, { ...entry, bytecode: undefined }]
                : [key, entry]
        )
    )
}

export function redactWorkflowSecretInputs(
    workflow: HogFlow,
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>
): HogFlow {
    const clone: HogFlow = structuredClone(workflow)
    for (const action of clone.actions ?? []) {
        if (!isFunctionAction(action) && !isTriggerFunction(action)) {
            continue
        }
        const config = action.config as {
            template_id?: string
            inputs?: Record<string, CyclotronJobInputType> | null
            mappings?: {
                inputs?: Record<string, CyclotronJobInputType> | null
                inputs_schema?: CyclotronJobInputSchemaType[]
            }[]
        }
        const template = config.template_id ? hogFunctionTemplatesById[config.template_id] : undefined
        if (config.inputs) {
            config.inputs = redactInputsRecord(config.inputs, template?.inputs_schema ?? undefined)
        }
        for (const mapping of config.mappings ?? []) {
            if (mapping.inputs) {
                mapping.inputs = redactInputsRecord(mapping.inputs, mapping.inputs_schema)
            }
        }
    }
    const trigger = clone.trigger as
        | { template_id?: string; inputs?: Record<string, CyclotronJobInputType> | null }
        | undefined
    if (trigger?.inputs) {
        const template = trigger.template_id ? hogFunctionTemplatesById[trigger.template_id] : undefined
        trigger.inputs = redactInputsRecord(trigger.inputs, template?.inputs_schema ?? undefined)
    }
    return clone
}

function emailValueOf(action: HogFlow['actions'][number]): Record<string, unknown> | null {
    if (!isEmailStep(action)) {
        return null
    }
    const value = (action.config as { inputs?: Record<string, CyclotronJobInputType> | null })?.inputs?.email?.value
    return value && typeof value === 'object' ? (value as Record<string, unknown>) : null
}

export const EDITOR_STATE_MAX_CHARS = 64_000

const DESIGN_ELIDED_MARKER =
    '[design elided for size: read it with workflows-get, or workflows-get-email-template for library templates]'

export function serializeWorkflowEditorState(
    workflow: HogFlow,
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
    editingEmailActionId: string | null = null
): string {
    const prepared = redactWorkflowSecretInputs(workflow, hogFunctionTemplatesById) as HogFlow & {
        editing_email_action_id?: string
    }
    if (editingEmailActionId) {
        prepared.editing_email_action_id = editingEmailActionId
    }
    for (const action of prepared.actions ?? []) {
        const email = emailValueOf(action)
        if (email?.design && email.html) {
            delete email.html
        }
    }
    const serialized = JSON.stringify(prepared)
    if (serialized.length <= EDITOR_STATE_MAX_CHARS) {
        return serialized
    }
    for (const action of prepared.actions ?? []) {
        const email = emailValueOf(action)
        if (email?.design) {
            email.design = DESIGN_ELIDED_MARKER
        }
    }
    return JSON.stringify(prepared)
}

export function buildWorkflowAgentContext(
    workflow: HogFlow | null,
    id: string,
    hogFunctionTemplatesById: Record<string, HogFunctionTemplateType>,
    editingEmailActionId: string | null = null
): AttachedContextItem[] {
    const items: AttachedContextItem[] = [PREAMBLE_CONTEXT_ITEM, SKILL_CHIP_CONTEXT_ITEM, EDITOR_STATE_CONTEXT_ITEM]
    if (id !== 'new') {
        items.push({
            type: 'hog_flow',
            key: id,
            label: workflow?.name || 'Current workflow',
            dismissGroup: EDITOR_STATE_DISMISS_GROUP,
        })
    }
    const editingEmail = id !== 'new' && !!findEmailAction(workflow, editingEmailActionId)
    if (workflow) {
        items.push({
            type: 'hog_flow_editor_state',
            hidden: true,
            dismissGroup: EDITOR_STATE_DISMISS_GROUP,
            value: serializeWorkflowEditorState(
                workflow,
                hogFunctionTemplatesById,
                editingEmail ? editingEmailActionId : null
            ),
        })
    }
    if (editingEmail) {
        items.push(...buildEmailEditingContextItems())
    }
    return items
}
