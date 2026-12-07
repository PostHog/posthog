import { areaFlag } from 'products/workflows/mcp/messagingPlacements'
import {
    queuedSend,
    SENDING_DOMAIN_STATUS_TOOL,
    sendFromCodeNotice,
    VERIFY_SENDING_DOMAIN_TOOL,
} from 'products/workflows/mcp/sendFromCodeNotice'

import type { GuidanceCall } from '../engine'
import type { GuidanceRule } from '../rule-schema'

export const MCP_GUIDANCE_SEND_FROM_CODE_FLAG = 'mcp-guidance-send-from-code'

function createsStaticCohort({ args }: GuidanceCall): boolean {
    return (args?.is_static ?? args?.isStatic) === true
}

const rules: GuidanceRule[] = [
    {
        id: 'cohorts-create-messaging',
        flag: areaFlag('mcp'),
        trigger: { tool: 'cohorts-create', outcome: 'success', presets: ['user'] },
        threshold: 1,
        maxPerSession: 1,
        oncePerUserDays: 30,
        suppressIfCalled: ['broadcasts-create', 'workflows-create'],
        requiresTool: ['broadcasts-create'],
        condition: ({ call }) => createsStaticCohort(call),
        experiment: {
            placement: 'mcp.after_cohorts_create',
            text: ({ attemptId }) =>
                'This static cohort can be the audience of a broadcast in broadcasts-create, ' +
                'through a batch trigger on the cohort. ' +
                `A broadcast for this cohort takes entry_attempt_id: "${attemptId}". ` +
                'The user reviews and launches a broadcast in the broadcast editor.',
        },
    },
    {
        id: 'workflows-test-send-to-server-code',
        flag: MCP_GUIDANCE_SEND_FROM_CODE_FLAG,
        trigger: { tool: 'workflows-send-email*', outcome: 'success', presets: ['user'] },
        threshold: 1,
        maxPerSession: 1,
        suppressIfCalled: [],
        requiresTool: [VERIFY_SENDING_DOMAIN_TOOL, SENDING_DOMAIN_STATUS_TOOL],
        condition: ({ call }) => queuedSend(call.confirmed?.verifiedArgs, call.result) !== undefined,
        text: async (call, productState) =>
            sendFromCodeNotice(
                queuedSend(call.confirmed?.verifiedArgs, call.result)!,
                await productState.project(call.confirmed?.projectId)
            ),
    },
]

export default rules
