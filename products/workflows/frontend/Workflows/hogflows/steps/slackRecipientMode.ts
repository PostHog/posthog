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

export function switchSlackStep<T extends SlackStep>(step: T, mode: SlackRecipientMode): T {
    const inputs = step.config.inputs
    const kept = Object.fromEntries(
        SHARED_INPUT_KEYS.filter((key) => hasValue(inputs?.[key]?.value)).map((key) => [key, inputs![key]])
    )
    // The worker overlays a step's mappings on its inputs, so the old template's mappings would
    // override the workspace the editor shows.
    const { mappings: _mappings, ...config } = step.config
    return {
        ...step,
        config: {
            ...config,
            template_id: TEMPLATE_ID_BY_MODE[mode],
            inputs: { ...kept, ...(mode === 'channel' && kept.text ? { blocks: { value: [] } } : {}) },
        },
    }
}

const isSet = (value: unknown): boolean => hasValue(value) && !(Array.isArray(value) && value.length === 0)

export function droppedSlackSettings(
    step: SlackStep,
    mode: SlackRecipientMode,
    inputsSchema: CyclotronJobInputSchemaType[]
): string[] {
    const inputs = sanitizeInputs({ inputs_schema: inputsSchema, inputs: step.config.inputs })
    const kept = switchSlackStep(step, mode).config.inputs ?? {}
    return inputsSchema
        .filter(({ key, default: defaultValue }) => {
            const value = inputs[key]?.value
            return !(key in kept) && isSet(value) && !objectsEqual(value, defaultValue)
        })
        .map(({ key, label }) => label || key)
}

export function savesOutput(outputVariable: unknown): boolean {
    return Array.isArray(outputVariable) ? outputVariable.length > 0 : !!outputVariable
}
