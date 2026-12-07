import { redactDestinationSecrets, redactDestinationSecretsInReplay } from './destinationSecretRedaction'

const WEBHOOK = 'https://hooks.example.com/services/T000/B000/fake-secret-path'

describe('destination secret redaction', () => {
    it.each([
        [
            'a nested webhook URL',
            { destinations: [{ type: 'slack', webhook_url: WEBHOOK, enabled: true }] },
            { destinations: [{ type: 'slack', webhook_url: 'redacted', enabled: true }] },
        ],
        [
            'a PagerDuty routing key',
            { type: 'pagerduty', pagerduty_routing_key: 'fake0000routing0000key', pagerduty_severity: 'error' },
            { type: 'pagerduty', pagerduty_routing_key: 'redacted', pagerduty_severity: 'error' },
        ],
        [
            'a camel-case webhook input with its value',
            { inputs: { webhookUrl: { value: WEBHOOK }, channel: { value: '#alerts' } } },
            { inputs: { webhookUrl: 'redacted', channel: { value: '#alerts' } } },
        ],
        [
            'the URL input of a webhook destination',
            {
                template_id: 'template-webhook',
                inputs: { url: { value: WEBHOOK }, body: { value: { insight_url: '{project.url}/insights/1' } } },
            },
            {
                template_id: 'template-webhook',
                inputs: { url: 'redacted', body: { value: { insight_url: '{project.url}/insights/1' } } },
            },
        ],
        [
            'the raw value of a created or rolled API key',
            {
                id: 'key-1',
                label: 'Terraform',
                mask_value: 'phx_...abcd',
                scopes: ['insight:read'],
                value: 'phx_fake0000key',
            },
            { id: 'key-1', label: 'Terraform', mask_value: 'phx_...abcd', scopes: ['insight:read'], value: 'redacted' },
        ],
    ])('masks %s', (_name, body, expected) => {
        expect(JSON.parse(redactDestinationSecrets(JSON.stringify(body)) as string)).toEqual(expected)
    })

    it.each([
        ['a body with no destination secret', JSON.stringify({ name: 'Errors', threshold: 10, url: WEBHOOK })],
        ['a body that only mentions a field name in a value', JSON.stringify({ description: 'set webhook_url' })],
        ['a key list that only holds masked values', JSON.stringify([{ id: 'key-1', mask_value: 'phx_...abcd' }])],
        ['a body the SDK already scrubbed', '[SessionRecording] Request body redacted as might contain: token'],
    ])('keeps %s byte for byte', (_name, body) => {
        expect(redactDestinationSecrets(body)).toBe(body)
    })

    it.each([
        ['is not JSON', `webhook_url=${encodeURIComponent(WEBHOOK)}`],
        ['nests deeper than the stack allows', `${'['.repeat(10000)}{"webhook_url":"x"}${']'.repeat(10000)}`],
    ])('replaces a body that names a secret field and %s', (_name, body) => {
        expect(redactDestinationSecrets(body)).toBe(
            '[SessionRecording] body redacted as might contain a destination secret'
        )
    })

    it('masks request and response bodies in replay network snapshots and leaves other requests unchanged', () => {
        const unrelated = { name: '/api/projects/1/insights/', requestBody: '{"name":"Errors"}', responseBody: null }
        const event = redactDestinationSecretsInReplay({
            event: '$snapshot',
            properties: {
                $snapshot_data: [
                    { type: 2, data: { node: {} } },
                    {
                        type: 6,
                        data: {
                            plugin: 'rrweb/network@1',
                            payload: {
                                requests: [
                                    unrelated,
                                    {
                                        name: '/api/projects/1/alerts/receivers/',
                                        requestBody: JSON.stringify({ webhook_url: WEBHOOK }),
                                        responseBody: JSON.stringify({ id: 'r1', pagerduty_routing_key: 'fake-key' }),
                                    },
                                ],
                            },
                        },
                    },
                ],
            },
        } as any)

        const [fullSnapshot, network] = event!.properties.$snapshot_data
        const [keptRequest, maskedRequest] = network.data.payload.requests
        expect(fullSnapshot).toEqual({ type: 2, data: { node: {} } })
        expect(keptRequest).toBe(unrelated)
        expect(maskedRequest.requestBody).toBe('{"webhook_url":"redacted"}')
        expect(maskedRequest.responseBody).toBe('{"id":"r1","pagerduty_routing_key":"redacted"}')
    })
    const replayRequests = (requests: Record<string, unknown>[]): Record<string, unknown>[] =>
        redactDestinationSecretsInReplay({
            event: '$snapshot',
            properties: { $snapshot_data: [{ type: 6, data: { plugin: 'rrweb/network@1', payload: { requests } } }] },
        } as any)!.properties.$snapshot_data[0].data.payload.requests

    it.each([
        [
            'a relative send log search',
            '/api/projects/2/transactional_email_log/?search=person%40example.com&limit=50',
            '/api/projects/2/transactional_email_log/',
        ],
        [
            'an absolute opt-out lookup with repeated identifiers',
            'https://app.example.com/api/environments/2/messaging_preferences/opt_outs/?identifiers=a%40example.com&identifiers=b%40example.com',
            'https://app.example.com/api/environments/2/messaging_preferences/opt_outs/',
        ],
        [
            'an overview filter with a fragment',
            '/api/projects/2/hog_flows/messaging_overview/?filter=tag%3Aonboarding&date_from=7d#results',
            '/api/projects/2/hog_flows/messaging_overview/',
        ],
        [
            'a send calendar read',
            '/api/projects/2/hog_flows/send_calendar/?date_from=-30d&owner=person%40example.com',
            '/api/projects/2/hog_flows/send_calendar/',
        ],
        [
            'a sending health search',
            '/api/projects/2/hog_flows/reputation/?search=launch',
            '/api/projects/2/hog_flows/reputation/',
        ],
        [
            'a workflow read by id',
            '/api/projects/2/hog_flows/0193a1b2-0000-7000-8000-000000000001/',
            '/api/projects/2/hog_flows/0193a1b2-0000-7000-8000-000000000001/',
        ],
        [
            'a workflow read by an uppercase id',
            '/API/projects/2/hog_flows/0193A1B2-0000-7000-8000-000000000001/?search=launch',
            '/API/projects/2/hog_flows/0193A1B2-0000-7000-8000-000000000001/',
        ],
        [
            'a suppression list read with no query',
            '/api/projects/2/messaging_suppressions/suppressions',
            '/api/projects/2/messaging_suppressions/suppressions',
        ],
        [
            'a person search by email and distinct id',
            '/api/environments/2/persons/?search=person%40example.com&email=person%40example.com&distinct_id=abc&limit=25',
            '/api/environments/2/persons/',
        ],
        [
            'a person read by id',
            'https://app.example.com/api/projects/2/persons/0193a1b2-0000-7000-8000-000000000001/',
            'https://app.example.com/api/projects/2/persons/0193a1b2-0000-7000-8000-000000000001/',
        ],
        [
            'a malformed person lookup',
            'http://[bad/api/environments/2/persons?email=person%40example.com',
            'http://[bad/api/environments/2/persons',
        ],
        [
            'a malformed absolute URL',
            'http://[bad/api/projects/2/workflow_email_log/?search=person%40example.com#x',
            'http://[bad/api/projects/2/workflow_email_log/',
        ],
    ])('redacts the bodies and searched values of %s', (_name, url, expectedName) => {
        const [redacted] = replayRequests([
            {
                name: url,
                requestBody: '{"identifiers":["a@example.com"]}',
                responseBody: '{"recipient":"a@example.com"}',
            },
        ])

        expect(redacted).toEqual({
            name: expectedName,
            requestBody: '[SessionRecording] body redacted as it holds personal data',
            responseBody: '[SessionRecording] body redacted as it holds personal data',
        })
    })

    it('drops the Link header of a personal data response and keeps its other headers', () => {
        const [redacted] = replayRequests([
            {
                name: '/api/projects/2/transactional_email_log/?search=person%40example.com',
                responseBody: null,
                responseHeaders: {
                    'Content-Type': 'application/json',
                    Link: '</api/projects/2/transactional_email_log/?search=person%40example.com&offset=50>; rel="next"',
                },
            },
        ])

        expect(redacted).toEqual({
            name: '/api/projects/2/transactional_email_log/',
            responseBody: null,
            responseHeaders: { 'Content-Type': 'application/json' },
        })
    })

    it.each([
        '/api/projects/2/hog_flows/?search=transactional_email_log',
        '/api/projects/2/persons_overview/?search=a%40example.com',
    ])('leaves %s, which only looks like a personal data path, unchanged', (name) => {
        const lookalike = {
            name,
            requestBody: null,
            responseBody: '{"results":[]}',
        }

        expect(replayRequests([lookalike])[0]).toEqual(lookalike)
    })
})
