import { escapeRegex } from 'lib/utils/actions'

import { CyclotronJobInputType } from '~/types'

import type { HogFlowAction } from '../types'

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
    config: { template_id: string; inputs?: SlackStepInputs }
    output_variable?: unknown
}

export function switchSlackStep<T extends SlackStep>(step: T, mode: SlackRecipientMode): T {
    const inputs = step.config.inputs
    const kept = SHARED_INPUT_KEYS.filter((key) => inputs?.[key]).map((key) => [key, inputs![key]])
    return {
        ...step,
        config: {
            ...step.config,
            template_id: TEMPLATE_ID_BY_MODE[mode],
            inputs: { ...Object.fromEntries(kept), ...(mode === 'channel' ? { blocks: { value: [] } } : {}) },
        },
        output_variable: null,
    }
}

type OutputMapping = { key: string; spread?: boolean | null }

function outputMappings(output: unknown): OutputMapping[] {
    return [output ?? []]
        .flat()
        .filter((mapping): mapping is OutputMapping => !!(mapping as Partial<OutputMapping> | null)?.key)
}

function textsIn(value: unknown): string[] {
    if (typeof value === 'string') {
        return [value]
    }
    return value && typeof value === 'object' ? Object.values(value).flatMap(textsIn) : []
}

function variableLookup({ key, spread }: OutputMapping): RegExp {
    const name = `${escapeRegex(key)}${spread ? '(?:_\\w+)?' : ''}`
    return new RegExp(`\\bvariables(?:\\.${name}\\b|\\[\\s*(['"])${name}\\1\\s*\\])`)
}

export function stepReadingOutputOf(steps: HogFlowAction[], stepId: string): { name: string; key: string } | null {
    const mappings = outputMappings(steps.find((step) => step.id === stepId)?.output_variable)
    for (const step of steps.filter((step) => step.id !== stepId)) {
        const texts = textsIn(step.config)
        const mapping = mappings.find((mapping) => texts.some((text) => variableLookup(mapping).test(text)))
        if (mapping) {
            return { name: step.name, key: mapping.key }
        }
    }
    return null
}
