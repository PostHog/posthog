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

const hasCustomText = (text: unknown, inputsSchema: CyclotronJobInputSchemaType[]): boolean =>
    hasValue(text) && !objectsEqual(text, inputsSchema.find(({ key }) => key === 'text')?.default)

export function switchSlackStep<T extends SlackStep>(
    step: T,
    mode: SlackRecipientMode,
    inputsSchema: CyclotronJobInputSchemaType[]
): T {
    const inputs = step.config.inputs
    const kept = Object.fromEntries(
        SHARED_INPUT_KEYS.filter((key) => hasValue(inputs?.[key]?.value)).map((key) => [key, inputs![key]])
    )
    const keepsPlainText = mode === 'channel' && hasCustomText(kept.text?.value, inputsSchema)
    // The worker overlays a step's mappings on its inputs, so the old template's mappings would
    // override the workspace the editor shows.
    const { mappings: _mappings, ...config } = step.config
    return {
        ...step,
        config: {
            ...config,
            template_id: TEMPLATE_ID_BY_MODE[mode],
            inputs: { ...kept, ...(keepsPlainText ? { blocks: { value: [] } } : {}) },
        },
    }
}

const isSet = (value: unknown): boolean => hasValue(value) && !(Array.isArray(value) && value.length === 0)

export function droppedSlackSettings(step: SlackStep, inputsSchema: CyclotronJobInputSchemaType[]): string[] {
    const inputs = sanitizeInputs({ inputs_schema: inputsSchema, inputs: step.config.inputs })
    const text = inputs.text?.value
    return inputsSchema
        .filter(({ key, default: defaultValue }) => {
            const value = inputs[key]?.value
            if (SHARED_INPUT_KEYS.includes(key)) {
                return false
            }
            if (key === 'blocks' && hasValue(text) && Array.isArray(value)) {
                return !objectsEqual(value, hasCustomText(text, inputsSchema) ? [] : defaultValue)
            }
            return isSet(value) && !objectsEqual(value, defaultValue)
        })
        .map(({ label }) => label)
}

export function savesOutput(outputVariable: unknown): boolean {
    return Array.isArray(outputVariable) ? outputVariable.length > 0 : !!outputVariable
}
