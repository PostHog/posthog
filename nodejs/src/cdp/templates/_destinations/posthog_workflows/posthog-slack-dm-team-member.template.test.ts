import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './posthog-slack-dm-team-member.template'

const INPUTS = {
    slack_workspace: { $integration_id: 42, access_token: 'xoxb-test' },
    recipient: 'ada@example.com',
    text: 'Ticket needs you',
}
const NON_BINDING_TIMEOUT_MS = 10_000
const HOG_FLOW_ID = '0193f4c1-7d2a-7b4e-9c3f-5a6b7c8d9e0f'
const WORKFLOW_STEP = { actionId: 'dm_member', actionStepCount: 0, hogFlow: { id: HOG_FLOW_ID } }

const sentBodies = (tester: TemplateTester): Record<string, unknown>[] =>
    tester.mockInternalFetch.mock.calls.map(([, options]) => parseJSON((options as { body: string }).body))

describe('message team member on Slack template', () => {
    const tester = new TemplateTester(template, { executionTimeoutMs: NON_BINDING_TIMEOUT_MS })

    beforeEach(async () => {
        await tester.beforeEach()
    })

    it('sends the workspace and message to the workflow route', async () => {
        tester.mockInternalFetchResponse({ status: 200, body: { outcome: 'sent', detail: 'The message was sent.' } })

        let response = await tester.invoke(INPUTS, undefined, WORKFLOW_STEP)
        response = await tester.resumeInvocation(response.invocation)

        const [url] = tester.mockInternalFetch.mock.calls[0] as unknown as [string]
        expect(url).toContain('/workflow_slack_team_member_messages/')
        expect(sentBodies(tester)[0]).toMatchObject({
            integration_id: 42,
            recipient: 'ada@example.com',
            text: 'Ticket needs you',
        })
        expect(response.error).toBeUndefined()
        expect(response.finished).toBe(true)
        expect(response.logs.map((log) => log.message)).toContain('The message was sent.')
    })

    it.each([
        ['the step is still sending', 409],
        ['it cannot check the flag or the member right now', 503],
    ])('sends the same idempotency key again when Django says %s', async (_reason, status) => {
        let firstRequestReceived: () => void = () => {}
        const firstRequest = new Promise<void>((resolve) => (firstRequestReceived = resolve))
        tester.mockInternalFetch
            .mockImplementationOnce(() => {
                firstRequestReceived()
                return Promise.resolve({ status, text: () => Promise.resolve('{"detail": "Trying again."}') })
            })
            .mockResolvedValueOnce({ status: 200, text: () => Promise.resolve('{"detail": "The message was sent."}') })
        jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate'] })
        let invoked
        try {
            let settled = false
            const pending = tester.invoke(INPUTS, undefined, WORKFLOW_STEP).finally(() => (settled = true))
            await Promise.race([firstRequest, pending])
            for (let step = 0; step < 200 && !settled; step++) {
                await jest.advanceTimersByTimeAsync(50)
            }
            if (!settled) {
                throw new Error('The invocation did not settle within 10 seconds of fake time')
            }
            invoked = await pending
        } finally {
            jest.useRealTimers()
        }
        const response = await tester.resumeInvocation(invoked.invocation)

        const [first, retry] = sentBodies(tester).map((body) => body.idempotency_key)
        expect(first).toEqual(expect.any(String))
        expect(retry).toEqual(first)
        expect(response.error).toBeUndefined()
    })

    it('sends the same idempotency key for a redelivered step and a new one for each pass and each workflow run', async () => {
        tester.mockInternalFetch.mockResolvedValue({
            status: 200,
            text: () => Promise.resolve('{"outcome": "sent", "detail": "The message was sent."}'),
        })
        const run = { ...WORKFLOW_STEP, invocationId: '0193f4c1-7d2a-7b4e-9c3f-000000000001' }

        await tester.invoke(INPUTS, undefined, run)
        await tester.invoke(INPUTS, undefined, run)
        await tester.invoke(INPUTS, undefined, { ...run, actionStepCount: 1 })
        await tester.invoke(INPUTS, undefined, { ...run, invocationId: '0193f4c1-7d2a-7b4e-9c3f-000000000002' })

        const keys = sentBodies(tester).map((body) => body.idempotency_key)
        expect(keys).toHaveLength(4)
        keys.forEach((key) => expect(key).toEqual(expect.stringMatching(/\S/)))
        const [first, redelivered, secondPass, otherRun] = keys
        expect(redelivered).toEqual(first)
        expect(new Set([first, secondPass, otherRun]).size).toEqual(3)
    })

    it('does not send again after a timeout, because Django may still be sending', async () => {
        tester.mockInternalFetch.mockRejectedValue(new DOMException('The operation timed out.', 'TimeoutError'))

        let response = await tester.invoke(INPUTS, undefined, WORKFLOW_STEP)
        response = await tester.resumeInvocation(response.invocation)

        expect(tester.mockInternalFetch).toHaveBeenCalledTimes(1)
        expect(response.error).toBeDefined()
    })

    it.each([408, 504])('does not send again after a %s gateway timeout', async (status) => {
        tester.mockInternalFetch.mockResolvedValue({ status, text: () => Promise.resolve('upstream timed out') })

        let response = await tester.invoke(INPUTS, undefined, WORKFLOW_STEP)
        response = await tester.resumeInvocation(response.invocation)

        expect(tester.mockInternalFetch).toHaveBeenCalledTimes(1)
        expect(response.error).toBeDefined()
    })

    it('does not send again after a gateway timeout whose body breaks off', async () => {
        tester.mockInternalFetch.mockResolvedValue({
            status: 504,
            text: () => Promise.reject(new Error('socket hang up')),
        })

        let response = await tester.invoke(INPUTS, undefined, WORKFLOW_STEP)
        response = await tester.resumeInvocation(response.invocation)

        expect(tester.mockInternalFetch).toHaveBeenCalledTimes(1)
        expect(response.error).toBeDefined()
    })

    it('fails the step with the reason Django gives', async () => {
        tester.mockInternalFetchResponse({
            status: 422,
            body: {
                detail: "The recipient 'ada@example.com' is not a member of this project, so PostHog did not message them.",
            },
        })

        let response = await tester.invoke(INPUTS, undefined, WORKFLOW_STEP)
        response = await tester.resumeInvocation(response.invocation)

        expect(response.error).toEqual(
            "Could not message the team member on Slack (422): The recipient 'ada@example.com' is not a member of this project, so PostHog did not message them."
        )
    })

    it('fails the step without calling Django for a recipient that is neither an email address nor a user ID', async () => {
        const response = await tester.invoke({ ...INPUTS, recipient: { id: 1 } }, undefined, WORKFLOW_STEP)

        expect(tester.mockInternalFetch).not.toHaveBeenCalled()
        expect(String(response.error)).toContain('The team member must be an email address or a PostHog user ID')
    })

    it('sends a PostHog user ID from a workflow variable as the recipient', async () => {
        tester.mockInternalFetchResponse({ status: 200, body: { outcome: 'sent', detail: 'The message was sent.' } })

        let response = await tester.invoke(
            { ...INPUTS, recipient: '{variables.assignee_id}' },
            { variables: { assignee_id: 1234 } },
            WORKFLOW_STEP
        )
        response = await tester.resumeInvocation(response.invocation)

        expect(sentBodies(tester)[0]).toMatchObject({ recipient: '1234' })
        expect(response.error).toBeUndefined()
    })
})
