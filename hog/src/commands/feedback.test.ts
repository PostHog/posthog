import { describe, expect, test } from 'bun:test'

import { EXIT_FAILURE, EXIT_SUCCESS, EXIT_USAGE } from '@/core/errors'
import { runHog, type HogRun } from '@/testing'

const TELEMETRY = 'https://us.i.posthog.com/i/v1/analytics/events'
const ON = { telemetryToken: 'phc_test' }
const AGENT = { CLAUDECODE: '1' }

function feedbackEvents(result: HogRun): { distinct_id: string; properties: Record<string, unknown> }[] {
    return result.requests
        .filter((request) => request.url === TELEMETRY)
        .flatMap((request: any) => request.body.batch)
        .filter((event: any) => event.event === 'cli feedback submitted')
}

describe('hog feedback', () => {
    test('sends a cli feedback event, with the first line as the summary', async () => {
        const result = await runHog(
            [
                'feedback',
                'hog query run cuts off long values\nA column with JSON in it ends after 40 characters.',
                '--sentiment',
                'negative',
                '--area',
                'hog query run',
                '--suggestion',
                'Wrap long values',
            ],
            { ...ON, env: AGENT, respond: () => ({ status: 200, body: { results: {} } }) }
        )

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toEqual({
            sent: true,
            dryRun: false,
            identified: false,
            type: 'cli',
            sentiment: 'negative',
            summary: 'hog query run cuts off long values',
            details: 'hog query run cuts off long values\nA column with JSON in it ends after 40 characters.',
        })
        expect(feedbackEvents(result)).toEqual([
            expect.objectContaining({
                properties: expect.objectContaining({
                    feedback_summary: 'hog query run cuts off long values',
                    feedback_details:
                        'hog query run cuts off long values\nA column with JSON in it ends after 40 characters.',
                    feedback_type: 'cli',
                    feedback_sentiment: 'negative',
                    feedback_product_area: 'hog query run',
                    feedback_suggested_improvement: 'Wrap long values',
                    cli: 'hog',
                    agent: 'claude-code',
                }),
            }),
        ])
    })

    test('sends feedback with telemetry off, without the install ID or the usage event', async () => {
        const result = await runHog(['feedback', 'The skills list is useful', '--no-telemetry'], {
            ...ON,
            env: AGENT,
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        const events = result.requests.filter((request) => request.url === TELEMETRY).flatMap((r: any) => r.body.batch)
        expect(events.map((event: any) => event.event)).toEqual(['cli feedback submitted'])
        expect(events[0].properties).not.toHaveProperty('install_id')
        expect(events[0].properties).not.toHaveProperty('$groups')
        expect(result.files['/home/test/.posthog/hog-telemetry-id']).toBeUndefined()
    })

    test.each([
        ['telemetry on', []],
        ['telemetry off', ['--no-telemetry']],
    ])('anonymous feedback with %s shares no ID with the install or the usage event', async (_name, flags) => {
        const result = await runHog(['feedback', 'hog is slow to start', ...flags], {
            ...ON,
            env: AGENT,
            files: { '/home/test/.posthog/hog-telemetry-id': 'linked-install-id\n' },
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ sent: true, identified: false })
        const events = result.requests.filter((request) => request.url === TELEMETRY).flatMap((r: any) => r.body.batch)
        const [feedback] = feedbackEvents(result)
        const usage = events.filter((event: any) => event.event !== 'cli feedback submitted')
        expect(feedback?.distinct_id).not.toBe('linked-install-id')
        expect(feedback?.properties).not.toHaveProperty('install_id')
        expect(feedback?.properties).not.toHaveProperty('invocation_id')
        for (const event of usage) {
            expect(event.distinct_id).not.toBe(feedback?.distinct_id)
            expect(event.properties.invocation_id).not.toBe(feedback?.distinct_id)
        }
    })

    test('feedback with telemetry off never opens the keychain', async () => {
        const host = 'https://us.posthog.com'
        let keychainReads = 0
        const result = await runHog(['feedback', 'hog is slow to start', '--no-telemetry'], {
            ...ON,
            env: AGENT,
            files: {
                '/home/test/.config/hog/settings.json': JSON.stringify({
                    logins: {
                        [host]: { '42': { store: 'keychain', type: 'personal_api_key', projectId: '42', host } },
                    },
                    host,
                }),
            },
            secrets: () => ({
                get: async () => {
                    keychainReads++
                    return null
                },
                set: async () => {},
                delete: async () => true,
            }),
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(keychainReads).toBe(0)
    })

    test('feedback from a stored login belongs to that PostHog user', async () => {
        const host = 'https://us.posthog.com'
        const result = await runHog(['feedback', 'hog is slow to start'], {
            ...ON,
            env: AGENT,
            files: {
                '/home/test/.config/hog/settings.json': JSON.stringify({
                    logins: {
                        [host]: { '42': { store: 'keychain', type: 'personal_api_key', projectId: '42', host } },
                    },
                    host,
                }),
            },
            keychain: { [`${host}#42`]: JSON.stringify({ apiKey: 'phx_secret' }) },
            respond: (url) =>
                url.endsWith('/api/users/@me/')
                    ? { status: 200, body: { distinct_id: 'user-distinct-id', organization: { id: 'org-1' } } }
                    : url.endsWith('/api/projects/42/')
                      ? { status: 200, body: { organization: 'org-1', uuid: 'project-uuid' } }
                      : { status: 200, body: { results: {} } },
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ sent: true, identified: true })
        expect(feedbackEvents(result)[0]?.distinct_id).toBe('user-distinct-id')
    })

    test('fails when PostHog does not take the feedback', async () => {
        const result = await runHog(['feedback', 'hog is slow to start'], {
            ...ON,
            env: AGENT,
            respond: () => ({ status: 503, body: {} }),
        })

        expect(result.exitCode).toBe(EXIT_FAILURE)
        expect(result.error().code).toBe('feedback_not_sent')
    })

    test.each([
        ['no feedback', ['feedback'], 'missing_feedback'],
        ['feedback over the limit', ['feedback', 'x'.repeat(5001)], 'feedback_too_long'],
    ])('%s is a usage error and sends nothing', async (_name, argv, code) => {
        const result = await runHog(argv, {
            ...ON,
            env: AGENT,
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_USAGE)
        expect(result.error().code).toBe(code)
        expect(result.error().feedback).toBeUndefined()
        expect(feedbackEvents(result)).toEqual([])
    })

    test('a person at the terminal is asked for the feedback', async () => {
        const result = await runHog(['feedback'], {
            ...ON,
            stdoutIsTTY: true,
            answers: ['The login page is clear'],
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.stdout).toContain('Sent your feedback to the PostHog team')
        expect(feedbackEvents(result)[0]?.properties.feedback_summary).toBe('The login page is clear')
    })

    test('--dry-run sends nothing', async () => {
        const result = await runHog(['feedback', 'hog is slow to start', '--dry-run'], {
            ...ON,
            env: AGENT,
            respond: () => ({ status: 200, body: { results: {} } }),
        })

        expect(result.exitCode).toBe(EXIT_SUCCESS)
        expect(result.json()).toMatchObject({ sent: false, dryRun: true })
        expect(feedbackEvents(result)).toEqual([])
    })
})
