import { objectsEqual } from 'lib/utils/objects'
import { sanitizeInputs } from 'scenes/hog-functions/configuration/hogFunctionConfigurationLogic'

import { CyclotronJobInputSchemaType, CyclotronJobInputType } from '~/types'

export const SLACK_CHANNEL_TEMPLATE_ID = 'template-slack'
export const SLACK_TEAM_MEMBER_TEMPLATE_ID = 'template-posthog-slack-dm-team-member'

export type SlackRecipientMode = 'channel' | 'team_member'

const SHARED_INPUT_KEYS = ['slack_workspace', 'text']

export const TEMPLATE_ID_BY_MODE: Record<SlackRecipientMode, string> = {
    channel: SLACK_CHANNEL_TEMPLATE_ID,
    team_member: SLACK_TEAM_MEMBER_TEMPLATE_ID,
}

export function slackRecipientMode(templateId: string | undefined): SlackRecipientMode | null {
    if (templateId === SLACK_CHANNEL_TEMPLATE_ID) {
        return 'channel'
    }
    if (templateId === SLACK_TEAM_MEMBER_TEMPLATE_ID) {
        return 'team_member'
    }
    return null
}

export type SlackStepInputs = Record<string, CyclotronJobInputType>

type SlackStep = {
    config: { template_id: string; inputs?: SlackStepInputs; mappings?: unknown }
}

const hasValue = (value: unknown): boolean =>
    value !== undefined && value !== null && (typeof value !== 'string' || value.trim() !== '')

// Slack shows a channel step's Blocks in place of its text, so a message of its own needs empty Blocks to show.
const hasOwnText = (text: unknown, inputsSchema: CyclotronJobInputSchemaType[]): boolean =>
    hasValue(text) && !objectsEqual(text, inputsSchema.find(({ key }) => key === 'text')?.default)

/** `inputsSchema` is the schema of the template the step switches to. */
export function switchSlackStep<T extends SlackStep>(
    step: T,
    mode: SlackRecipientMode,
    inputsSchema: CyclotronJobInputSchemaType[]
): T {
    const inputs = step.config.inputs
    const kept = Object.fromEntries(
        SHARED_INPUT_KEYS.filter((key) => hasValue(inputs?.[key]?.value)).map((key) => [key, inputs![key]])
    )
    // Without Blocks, the editor seeds the template's default ones, as on a new step.
    const plainText = mode === 'channel' && hasOwnText(kept.text?.value, inputsSchema)
    // The worker overlays a step's mappings on its inputs, so the old template's mappings would
    // override the workspace the editor shows.
    const { mappings: _mappings, ...config } = step.config
    return {
        ...step,
        config: {
            ...config,
            template_id: TEMPLATE_ID_BY_MODE[mode],
            inputs: { ...kept, ...(plainText ? { blocks: { value: [] } } : {}) },
        },
    }
}

const isSet = (value: unknown): boolean => hasValue(value) && !(Array.isArray(value) && value.length === 0)

export function droppedSlackSettings(step: SlackStep, inputsSchema: CyclotronJobInputSchemaType[]): string[] {
    const inputs = sanitizeInputs({ inputs_schema: inputsSchema, inputs: step.config.inputs })
    // A switch back seeds empty Blocks under the step's own message, so it would not bring default Blocks back.
    const ownText = hasOwnText(inputs.text?.value, inputsSchema)
    return inputsSchema
        .filter(({ key, default: defaultValue }) => {
            const value = inputs[key]?.value
            return (
                !SHARED_INPUT_KEYS.includes(key) &&
                isSet(value) &&
                (!objectsEqual(value, defaultValue) || (key === 'blocks' && ownText))
            )
        })
        .map(({ label }) => label)
}

export function savesOutput(outputVariable: unknown): boolean {
    return Array.isArray(outputVariable) ? outputVariable.length > 0 : !!outputVariable
}
