import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './sequenzy.template'

describe('Sequenzy destination', () => {
    const tester = new TemplateTester(template)
    const inputs = { companyId: 'company_123', webhookSecret: 'test-secret', email: 'user@example.com', properties: {} }

    beforeEach(async () => {
        await tester.beforeEach()
    })

    it('forwards only mapped fields, preserves the event ID and protects the subscriber address', async () => {
        const event = {
            event: 'trial_started',
            uuid: 'event-1',
            timestamp: '2026-01-01T10:00:00Z',
            distinct_id: 'user-1',
        }
        const result = await tester.invoke(
            { ...inputs, properties: { plan: 'basic', email: 'other@example.com' } },
            { event: { ...event, properties: { private: 'omit' } } }
        )
        expect(result.error).toBeUndefined()
        const request = result.invocation.queueParameters as any
        expect(request.url).toBe('https://api.sequenzy.com/api/webhooks/posthog/company_123')
        expect(request.method).toBe('POST')
        expect(request.headers).toEqual({ 'X-Webhook-Secret': 'test-secret', 'Content-Type': 'application/json' })
        expect(parseJSON(request.body)).toEqual({
            event: { ...event, properties: { plan: 'basic', email: inputs.email } },
        })
        const response = await tester.invokeFetchResponse(result.invocation, { status: 200, body: { success: true } })
        expect(response.finished).toBe(true)
        expect(response.error).toBeUndefined()
    })

    it('skips anonymous activity', async () => {
        const result = await tester.invoke({ ...inputs, email: '' })
        expect(result.finished).toBe(true)
        expect(result.error).toBeUndefined()
    })

    it('rejects a pasted webhook URL in the company field', async () => {
        const result = await tester.invoke({ ...inputs, companyId: 'https://example.com' })
        expect(result.error).toContain('company ID')
    })

    it.each([401, 429, 500])('reports HTTP %i without logging the response body', async (status) => {
        const result = await tester.invoke(inputs)
        const response = await tester.invokeFetchResponse(result.invocation, { status, body: { message: 'private' } })
        expect(response.error).toBe(`Sequenzy webhook failed (status ${status})`)
    })
})
