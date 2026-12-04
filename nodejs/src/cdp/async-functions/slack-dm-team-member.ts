import { DateTime } from 'luxon'

import { HogFlow } from '~/cdp/schema/hogflow'
import { defaultConfig } from '~/common/config/config'

import { registerAsyncFunction } from '../async-function-registry'
import { PosthogJwtAudience } from '../utils/jwt-utils'
import { ScopedServiceJwt } from '../utils/scoped-service-jwt'
import { workflowStepDispatchKeyFromInvocation } from '../utils/workflow-step-dispatch-key'
import { callInternalApi } from './internal-api-call'

const SLACK_DM_TEAM_MEMBER_TIMEOUT_MS = 20_000

let slackDmTeamMemberJwt: ScopedServiceJwt | undefined
const getSlackDmTeamMemberJwt = (): ScopedServiceJwt =>
    (slackDmTeamMemberJwt ??= new ScopedServiceJwt(
        PosthogJwtAudience.WORKFLOW_SLACK_DM_TEAM_MEMBER,
        defaultConfig.WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRET
    ))

type SlackDmTeamMemberPayload = {
    integration_id: number
    recipient: string
    text: string
}

const parseRecipient = (recipient: unknown): string => {
    if (typeof recipient === 'number' && Number.isSafeInteger(recipient) && recipient > 0) {
        return String(recipient)
    }
    if (recipient === undefined || recipient === null || typeof recipient === 'string') {
        return (recipient ?? '').trim()
    }
    throw new Error('The team member must be an email address or a PostHog user ID')
}

const parsePayload = (args: any[]): SlackDmTeamMemberPayload => {
    const [payload] = args as [Record<string, unknown> | undefined]
    const integrationId = payload?.integration_id
    if (typeof integrationId !== 'number' || !Number.isSafeInteger(integrationId) || integrationId < 1) {
        throw new Error('Choose a Slack workspace')
    }
    const text = typeof payload?.text === 'string' ? payload.text.trim() : ''
    if (!text) {
        throw new Error('Write a message')
    }
    return {
        integration_id: integrationId,
        recipient: parseRecipient(payload?.recipient),
        text,
    }
}

registerAsyncFunction('postHogSlackDmTeamMember', {
    execute: async (args, context, result) => {
        const payload = parsePayload(args)

        const hogFlow = (context.invocation as { hogFlow?: HogFlow }).hogFlow
        const idempotencyKey = workflowStepDispatchKeyFromInvocation(context.invocation)
        if (!hogFlow?.id || !idempotencyKey) {
            throw new Error('Message team member on Slack only runs inside a workflow')
        }

        const jwt = getSlackDmTeamMemberJwt()
        if (!jwt.enabled) {
            throw new Error(
                'Message team member on Slack is not configured. Set WORKFLOW_SLACK_DM_TEAM_MEMBER_JWT_SECRET on the worker and Django to matching keys.'
            )
        }
        await callInternalApi(context, result, {
            jwt,
            path: `/api/projects/${context.invocation.teamId}/workflow_slack_team_member_messages/`,
            method: 'POST',
            entityClaims: { hog_flow_id: hogFlow.id },
            body: JSON.stringify({ ...payload, idempotency_key: idempotencyKey }),
            retriableStatuses: [409],
            timeoutMs: SLACK_DM_TEAM_MEMBER_TIMEOUT_MS,
            retryOnTimeout: false,
            neverRetryStatuses: [408, 504],
        })
    },
    mock: (args, logs) => {
        const { recipient } = parsePayload(args)
        logs.push({
            level: 'info',
            timestamp: DateTime.now(),
            message: 'Message team member on Slack was mocked. Nobody was sent a message.',
        })
        if (!recipient) {
            return {
                status: 200,
                body: {
                    outcome: 'skipped',
                    detail: 'The recipient is empty, so no Slack message was sent.',
                    slack_user_id: null,
                },
            }
        }
        return {
            status: 200,
            body: { outcome: 'sent', detail: 'Mocked: no message was sent.', slack_user_id: 'U0MOCK' },
        }
    },
})
