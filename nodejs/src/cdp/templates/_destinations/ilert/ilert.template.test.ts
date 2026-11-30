import { CyclotronJobInvocationResult } from '~/cdp/types'
import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './ilert.template'

const EVENTS_URL = 'https://api.ilert.com/api/events'

describe('ilert template', () => {
    const tester = new TemplateTester(template)

    beforeEach(async () => {
        await tester.beforeEach()
    })

    const inputs = (overrides: Record<string, unknown> = {}): Record<string, unknown> => ({
        api_key: 'il1api0000000000000000000000000000',
        event_type: 'ALERT',
        alert_key: 'posthog-alert-1',
        summary: 'Log alert Checkout errors is firing',
        details: 'More than 100 errors in 5 minutes',
        priority: 'HIGH',
        custom_details: { threshold: 100 },
        links: [{ href: 'https://example.com/alert', text: 'View alert' }],
        ...overrides,
    })

    const sentBody = (response: CyclotronJobInvocationResult): Record<string, any> => {
        const params = response.invocation.queueParameters as { body: string }
        return parseJSON(params.body)
    }

    it('sends an alert to the ilert events API', async () => {
        const response = await tester.invoke(inputs())

        expect(response.error).toBeUndefined()
        expect(response.invocation.queueParameters).toMatchObject({
            type: 'fetch',
            url: EVENTS_URL,
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
        })
        expect(sentBody(response)).toEqual({
            apiKey: 'il1api0000000000000000000000000000',
            eventType: 'ALERT',
            alertKey: 'posthog-alert-1',
            summary: 'Log alert Checkout errors is firing',
            details: 'More than 100 errors in 5 minutes',
            priority: 'HIGH',
            customDetails: { threshold: 100 },
            links: [{ href: 'https://example.com/alert', text: 'View alert' }],
        })

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, { status: 202, body: {} })
        expect(fetchResponse.finished).toBe(true)
        expect(fetchResponse.error).toBeUndefined()
    })

    it('leaves out empty optional fields and the default priority on an alert', async () => {
        const response = await tester.invoke(
            inputs({ alert_key: '', details: '', priority: 'DEFAULT', custom_details: {}, links: [] })
        )

        expect(sentBody(response)).toEqual({
            apiKey: 'il1api0000000000000000000000000000',
            eventType: 'ALERT',
            summary: 'Log alert Checkout errors is firing',
        })
    })

    it.each(['', null])('sends a fallback summary when the summary renders as %p', async (summary) => {
        const response = await tester.invoke(inputs({ summary }))

        expect(sentBody(response).summary).toBe('PostHog event')
    })

    it.each(['ACCEPT', 'RESOLVE'])('sends only the key fields for %s', async (eventType) => {
        const response = await tester.invoke(inputs({ event_type: eventType }))

        expect(sentBody(response)).toEqual({
            apiKey: 'il1api0000000000000000000000000000',
            eventType,
            alertKey: 'posthog-alert-1',
            summary: 'Log alert Checkout errors is firing',
        })
    })

    it.each([
        ['ACCEPT', 'accept'],
        ['RESOLVE', 'resolve'],
    ])('needs an alert key to %s an alert', async (eventType, verb) => {
        const response = await tester.invoke(inputs({ event_type: eventType, alert_key: '' }))

        expect(response.error).toContain(`An alert key is required to ${verb} an alert.`)
        expect(response.invocation.queueParameters).toBeFalsy()
    })

    it('rejects an unknown event type', async () => {
        const response = await tester.invoke(inputs({ event_type: 'trigger' }))

        expect(response.error).toContain('Unsupported event type "trigger"')
        expect(response.invocation.queueParameters).toBeFalsy()
    })

    it.each([
        ['RESOLVE', 'NONE_OPEN_FOR_KEY'],
        ['ACCEPT', 'NONE_OPEN_FOR_KEY'],
        ['ACCEPT', 'ALREADY_ACCEPTED'],
    ])('does not fail a %s that ilert answers with %s', async (eventType, code) => {
        const response = await tester.invoke(inputs({ event_type: eventType }))

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, {
            status: 400,
            body: { status: 400, message: 'No open alert', code },
        })
        expect(fetchResponse.finished).toBe(true)
        expect(fetchResponse.error).toBeUndefined()
    })

    it.each([
        ['an alert answered with 400', 'ALERT', 400, { status: 400, message: 'Invalid event', code: 'ERROR' }],
        ['a resolve answered with a key error', 'RESOLVE', 400, { status: 400, message: 'Bad key', code: 'KEY_ERROR' }],
        ['an alert answered with 500', 'ALERT', 500, { message: 'Internal error' }],
        ['an alert answered with a redirect', 'ALERT', 301, {}],
    ])('fails %s', async (_label, eventType, status, body) => {
        const response = await tester.invoke(inputs({ event_type: eventType }))

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, { status, body })
        expect(fetchResponse.error).toContain(`ilert rejected the event: ${status}`)
    })
})
