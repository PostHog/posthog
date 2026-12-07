import { redactPushSendsInReplay } from './pushSendRedaction'

const BODY = JSON.stringify({ template_id: 't', distinct_id: 'ada', message_data: { code: '123456' } })
const RESPONSE = JSON.stringify({ logs: [{ message: 'Sending push: Your code is 123456' }] })
const REDACTED = '[SessionRecording] body redacted as it holds the values of a push send'

const recorded = (requests: unknown[]): any => ({
    event: '$snapshot',
    properties: {
        $snapshot_data: [
            { type: 2, data: { node: {} } },
            { type: 6, data: { plugin: 'rrweb/network@1', payload: { requests } } },
        ],
    },
})
const requestsOf = (event: any): any[] => event.properties.$snapshot_data[1].data.payload.requests

describe('push send redaction', () => {
    it.each([
        ['a single send', 'https://us.posthog.com/api/projects/1/messaging/send/push/', REDACTED],
        ['a batch send', '/api/projects/1/messaging/send/push_batch/', REDACTED],
        ['a send with a query', '/api/projects/1/messaging/send/push?x=1', REDACTED],
        ['a broadcast test send', 'https://us.posthog.com/api/projects/1/hog_flows/new/invocations/', REDACTED],
        ['a saved workflow test send', '/api/environments/1/hog_flows/0190-abc/invocations', REDACTED],
        ['a destination test send', '/api/projects/1/hog_functions/0190-abc/invocations/', REDACTED],
        ['a send with a format suffix', '/api/projects/1/messaging/send/push.json', REDACTED],
        ['a test send with a format suffix', '/api/projects/1/hog_flows/new/invocations.json?x=1', REDACTED],
        ['the workflow list', '/api/projects/1/hog_flows/', BODY],
        ['an email send', '/api/projects/1/messaging/send/email/', BODY],
        ['the push numbers', '/api/projects/1/transactional_push_log/stats/', REDACTED],
        ['the push log with a format suffix and a slash', '/api/projects/1/transactional_push_log.json/', REDACTED],
        ['the email log with a format suffix and a slash', '/api/projects/1/transactional_email_log.json/', REDACTED],
        ['the email numbers', '/api/projects/1/transactional_email_log/stats/?date_from=-7d', BODY],
        ['the push page', '/api/projects/1/messaging_templates/push/', BODY],
    ])('redacts only the bodies of a push send: %s', (_name, name, body) => {
        const response = body === BODY ? RESPONSE : REDACTED
        const event = redactPushSendsInReplay(recorded([{ name, requestBody: BODY, responseBody: RESPONSE }]))

        expect(requestsOf(event)).toEqual([{ name, requestBody: body, responseBody: response }])
    })

    it.each([
        ['a push template created', { type: 'push', content: { push: { title: 'Code {{ variables.code }}' } } }, true],
        ['a push template read back', { results: [{ type: 'push', content: { push: { link: 'https://x' } } }] }, true],
        ['an email template', { type: 'email', content: { email: { subject: 'Hi' } } }, false],
    ])('redacts the bodies of %s only when it holds push content', (_name, template, redacted) => {
        const name = '/api/environments/1/messaging_templates/0190-abc/'
        const body = JSON.stringify(template)
        const event = redactPushSendsInReplay(recorded([{ name, requestBody: body, responseBody: body }]))

        const expected = redacted ? REDACTED : body
        expect(requestsOf(event)).toEqual([{ name, requestBody: expected, responseBody: expected }])
    })

    it.each([
        ['the run logs', '/api/environments/1/query/', 'SELECT message FROM log_entries WHERE log_source_id = 1', true],
        ['the sends', '/api/projects/1/query/HogQLQuery/', 'SELECT * FROM posthog.hog_invocation_results', true],
        ['another query', '/api/environments/1/query/', 'SELECT count() FROM events', false],
    ])('redacts the bodies of a query for %s only', (_name, name, query, redacted) => {
        const body = JSON.stringify({ query: { kind: 'HogQLQuery', query } })
        const event = redactPushSendsInReplay(recorded([{ name, requestBody: body, responseBody: RESPONSE }]))

        expect(requestsOf(event)).toEqual([
            { name, requestBody: redacted ? REDACTED : body, responseBody: redacted ? REDACTED : RESPONSE },
        ])
    })

    it.each([
        ['a test send', '/api/projects/1/hog_flows/new/invocations/'],
        ['the push log', '/api/projects/1/transactional_push_log/?limit=50&date_from=2026-11-01'],
        ['the email log', '/api/projects/1/transactional_email_log/?limit=50'],
        ['one email log entry', '/api/projects/1/transactional_email_log/0190-abc/'],
    ])('redacts a response recorded without its request: %s', (_name, name) => {
        const event = redactPushSendsInReplay(recorded([{ name, responseBody: RESPONSE }]))

        expect(requestsOf(event)).toEqual([{ name, responseBody: REDACTED }])
    })

    it('removes the searched recipient from an email log request', () => {
        const event = redactPushSendsInReplay(
            recorded([{ name: '/api/projects/1/transactional_email_log/?search=ada%40example.com&limit=50' }])
        )

        expect(requestsOf(event)).toEqual([
            { name: '/api/projects/1/transactional_email_log/?search=[redacted]&limit=50' },
        ])
    })

    it('removes the searched recipient from a push log request', () => {
        const event = redactPushSendsInReplay(
            recorded([
                { name: '/api/projects/1/transactional_push_log/?limit=50&search=ada%40example.com&status=sent' },
            ])
        )

        expect(requestsOf(event)).toEqual([
            { name: '/api/projects/1/transactional_push_log/?limit=50&search=[redacted]&status=sent' },
        ])
    })

    it.each([
        ['a workflow with a push step', '/api/environments/1/hog_flows/0190-abc/', 'template-native-push', true],
        [
            'a workflow version with a push step',
            '/api/environments/1/hog_flows/0190-abc/versions/',
            'template-native-push',
            true,
        ],
        [
            'a workflow template with a push step',
            '/api/projects/1/hog_flow_templates/0190-abc/',
            'template-native-push',
            true,
        ],
        ['a workflow without a push step', '/api/environments/1/hog_flows/0190-abc/', 'template-email', false],
    ])('redacts %s only when it holds a push step', (_name, name, templateId, redacted) => {
        const body = JSON.stringify({
            actions: [{ config: { template_id: templateId, inputs: { title: { value: 'Code 1' } } } }],
        })
        const event = redactPushSendsInReplay(recorded([{ name, responseBody: body }]))

        expect(requestsOf(event)).toEqual([{ name, responseBody: redacted ? REDACTED : body }])
    })

    it('leaves an event without a push send as it is', () => {
        const event = recorded([
            { name: '/api/projects/1/insights/', requestBody: BODY },
            { name: '/messaging/send/push/' },
        ])

        expect(redactPushSendsInReplay(event)).toBe(event)
    })
})
