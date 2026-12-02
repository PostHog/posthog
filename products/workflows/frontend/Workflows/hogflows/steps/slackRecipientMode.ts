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

export function stepReadingOutputOf(steps: HogFlowAction[], stepId: string): { name: string; key: string } | null {
    const output = steps.find((step) => step.id === stepId)?.output_variable
    const keys = [output ?? []].flat().map((mapping) => mapping.key)
    for (const step of steps.filter((step) => step.id !== stepId)) {
        const key = keys.find((key) => new RegExp(`\\bvariables\\.${escapeRegex(key)}\\b`).test(JSON.stringify(step)))
        if (key) {
            return { name: step.name, key }
        }
    }
    return null
}
