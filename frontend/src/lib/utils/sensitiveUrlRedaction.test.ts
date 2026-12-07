import type { CaptureResult } from 'posthog-js'

import { redactSensitiveUrl, redactSensitiveUrls, replayBlockClassFor } from './sensitiveUrlRedaction'

const USER = '0190f1a2-3b4c-7d5e-8f60-718293a4b5c6'
const INVITE = '0190f1a2-9c8b-7a69-8584-736251403f2e'
const OTHER_INVITE = '0190f1a2-1111-7222-8333-444455556666'
const TOKEN = 'cxmplq-0123456789abcdef0123456789abcdef'
const RESET_URL = `https://us.posthog.com/reset/${USER}/${TOKEN}`
const INVITE_URL = `https://us.posthog.com/signup/${INVITE}`
const REDACTED_BODY = '[SessionRecording] body redacted as might contain an invite'

function redactWithinDecodeBudget(text: string, budget: number): string {
    const replace = String.prototype.replace
    let decoded = 0
    String.prototype.replace = function (this: string, ...args: unknown[]): string {
        decoded += this.length
        if (decoded > budget) {
            throw new Error(`Decoded more than ${budget} characters`)
        }
        return replace.apply(this, args as Parameters<typeof replace>)
    } as typeof replace
    try {
        return redactSensitiveUrl(text)
    } finally {
        String.prototype.replace = replace
    }
}

function capture(fields: Partial<CaptureResult>): CaptureResult {
    return { uuid: 'example', event: '$pageview', properties: {}, ...fields } as CaptureResult
}

describe('redactSensitiveUrl', () => {
    it.each([
        ['a password reset link', RESET_URL, `https://us.posthog.com/reset/${USER}/:token`],
        ['a two-factor reset link', `/reset_2fa/${USER}/${TOKEN}?x=1`, `/reset_2fa/${USER}/:token?x=1`],
        ['an email verification link', `/verify_email/${USER}/${TOKEN}`, `/verify_email/${USER}/:token`],
        ['an invite link', INVITE_URL, 'https://us.posthog.com/signup/:id'],
        ['an invite request', `/api/signup/${INVITE}/`, '/api/signup/:id/'],
        ['a reset request', `/api/reset/${USER}/?token=${TOKEN}`, `/api/reset/${USER}/?token=:token`],
        [
            'a reset request with a long parameter before the token',
            `/api/reset/${USER}/?x=${'a'.repeat(300)}&token=${TOKEN}`,
            `/api/reset/${USER}/?x=${'a'.repeat(300)}&token=:token`,
        ],
        [
            'a two-factor reset request',
            `https://us.posthog.com/api/reset_2fa/${USER}/?a=1&token=${TOKEN}&b=2`,
            `https://us.posthog.com/api/reset_2fa/${USER}/?a=1&token=:token&b=2`,
        ],
        ['an encoded redirect to an invite', `/login?next=%2Fsignup%2F${INVITE}`, '/login?next=%2Fsignup%2F:id'],
        [
            'an encoded redirect to a reset',
            `/login?next=%2Freset%2F${USER}%2F${TOKEN}`,
            `/login?next=%2Freset%2F${USER}%2F:token`,
        ],
        [
            'a social login link that returns to a two-factor reset',
            `/login/google-oauth2/?next=%2Freset_2fa%2F${USER}%2F${TOKEN}`,
            `/login/google-oauth2/?next=%2Freset_2fa%2F${USER}%2F:token`,
        ],
        ['a social login link from an invite', `/login/github/?invite_id=${INVITE}`, '/login/github/?invite_id=:id'],
        [
            'a provisioning login link with extra slashes',
            `https://us.posthog.com/agentic//login//?team_id=2&to%6Ben=${TOKEN}#${TOKEN}`,
            'https://us.posthog.com/agentic//login//?:query',
        ],
        [
            'a Stripe login link in an element chain',
            `a:attr__href="/api/partners//stripe/login/?utm=it's&token=${TOKEN}"nth-child="1"`,
            'a:attr__href="/api/partners//stripe/login/?:query"nth-child="1"',
        ],
        [
            'an encoded redirect to a social login link from an invite',
            `/login?next=%2Flogin%2Fsaml%2F%3Fidp%3Dposthog_custom%26invite_id%3D${INVITE}`,
            '/login?next=%2Flogin%2Fsaml%2F%3Fidp%3Dposthog_custom%26invite_id%3D:id',
        ],
        [
            'an autocaptured social login link from an invite',
            `a.block:attr__class="block ph-replay-block"attr__href="/login/google-oauth2/?invite_id=${INVITE}"`,
            'a.block:attr__class="block ph-replay-block"attr__href="/login/google-oauth2/?invite_id=:id"',
        ],
        [
            'an element chain',
            `a:attr__href="/signup/${INVITE}"href="/signup/${INVITE}"nth-child="1"`,
            'a:attr__href="/signup/:id"href="/signup/:id"nth-child="1"',
        ],
        [
            'element text',
            `Copy https://us.posthog.com/signup/${INVITE.toUpperCase()} to share`,
            'Copy https://us.posthog.com/signup/:id to share',
        ],
        [
            'a messages search on the messaging hub',
            '/project/2/messaging?section=messages&mq=tag%3Alaunch%20person%40example.com&ms=25#top',
            '/project/2/messaging?:query',
        ],
        [
            'an activity search on a messaging hub tab',
            'https://us.posthog.com/project/2/messaging/activity?aq=status%3Abounced&as=0',
            'https://us.posthog.com/project/2/messaging/activity?:query',
        ],
        [
            'a messaging hub search under an encoded parameter name',
            '/project/2/messaging?%6dq=person%40example.com&section=messages',
            '/project/2/messaging?:query',
        ],
        [
            'a messaging hub search under a double-encoded parameter name',
            '/project/2/messaging?%256dq=person%2540example.com',
            '/project/2/messaging?:query',
        ],
        [
            'an encoded redirect to a messaging hub search',
            '/login?next=%2Fproject%2F2%2Fmessaging%3Fsection%3Dmessages%26mq%3Dtag%253Alaunch%26ms%3D25',
            '/login?next=%2Fproject%2F2%2Fmessaging?:query',
        ],
        [
            'a double-encoded redirect to a messaging hub search',
            '/login?next=%252Fproject%252F2%252Fmessaging%253F%25256dq%253Dperson',
            '/login?next=%252Fproject%252F2%252Fmessaging?:query',
        ],
        [
            'a messaging hub search under an encoded path',
            '/project/2/%6dessaging?mq=secret@example.com',
            '/project/2/%6dessaging?:query',
        ],
        [
            'a messaging hub search whose path and separator are double-encoded',
            '/project/2/%256dessaging%253Fmq%253Dsecret',
            '/project/2/%256dessaging?:query',
        ],
        ['a messaging hub fragment', '/project/2/messaging#secret=1', '/project/2/messaging#:fragment'],
        [
            'a messaging hub search after repeated trailing slashes',
            '/project/2/messaging/activity///?aq=person@example.com',
            '/project/2/messaging/activity///?:query',
        ],
        [
            'a messaging hub search after more trailing slashes than the path window',
            `/project/2/messaging${'/'.repeat(300)}?mq=secret`,
            `/project/2/messaging${'/'.repeat(300)}?:query`,
        ],
        [
            'a messaging hub search after encoded trailing slashes',
            `/project/2/messaging${'%2F%252f'.repeat(100)}#secret`,
            `/project/2/messaging${'%2F%252f'.repeat(100)}#:fragment`,
        ],
        [
            'a messaging hub search after a slash escaped twice',
            '/project/1/messaging%25%32%46?mq=secret',
            '/project/1/messaging%25%32%46?:query',
        ],
        [
            'a messaging hub fragment after two slashes escaped twice',
            '/messaging%25%32%46%25%32%46#frag',
            '/messaging%25%32%46%25%32%46#:fragment',
        ],
        [
            'a messaging hub fragment that starts with an apostrophe',
            "/project/2/messaging#'alice@example.com",
            '/project/2/messaging#:fragment',
        ],
        ['a messaging hub search with an apostrophe', "/project/2/messaging?mq=O'Brien", '/project/2/messaging?:query'],
        [
            'a single-quoted messaging hub link',
            "<a href='/project/2/messaging?mq=alice@example.com'>",
            "<a href='/project/2/messaging?:query'>",
        ],
    ])('replaces the secret in %s', (_name, text, expected) => {
        expect(redactSensitiveUrl(text)).toBe(expected)
    })

    it.each([
        `/verify_email/${USER}`,
        `/verify_email/${USER}?reason=x`,
        '/signup',
        '/api/signup/precheck',
        '/reset',
        `/reset/${USER}/:token`,
        '/signup/:id',
        'https://us.posthog.com/project/1/insights',
        '/project/1/insights?mq=kept',
        '/project/2/insights?search=funnel',
        '/project/2/workflows?tab=all',
        '/project/2/messaging_preferences?limit=10',
        '/project/1/messaging',
        '/project/1/insights///?q=1',
        '/project/2/messaging-docs///?q=1',
        '/project/1/insights%25%32%46?q=1',
        '/messaging-docs%25%32%46?q=1',
    ])('keeps %s', (text) => {
        expect(redactSensitiveUrl(text)).toBe(text)
    })

    // The scan decodes a bounded window before each separator. A window that grows with the text decodes a number of
    // characters that grows with the square of its length, so a budget on the decoded characters catches it without a
    // clock. The budget throws as soon as it runs out, so a regression fails at once instead of running for minutes.
    it.each<[string, string, string?]>([
        ['reset links', `/reset/${USER}/?next=`.repeat(20_000)],
        ['separators after runs of slashes', `/insights${'/%2F%252F'.repeat(100)}?`.repeat(2_000)],
        ['encoded separators with nothing between them', '%3f'.repeat(50_000)],
        [
            'nested redirects to a messaging hub search',
            `/login?next=${'%2Fmessaging%3Fnext%3D'.repeat(10_000)}secret`,
            '/login?next=%2Fmessaging?:query',
        ],
        ...['/', '%2F', '%252F'].flatMap((slash): [string, string][] => [
            [`${slash} before a kept search`, `/project/1/insights${slash.repeat(50_000)}?q=1`],
            [`${slash} before a messaging hub search`, `/project/1/messaging${slash.repeat(50_000)}?mq=secret`],
        ]),
    ])('redacts a long text of %s and decodes each part of it a bounded number of times', (...[, text, redacted]) => {
        const expected = redacted ?? text.replace('?mq=secret', '?:query')

        expect(redactWithinDecodeBudget(text, 20 * text.length)).toBe(expected)
    })
})

describe('replayBlockClassFor', () => {
    it('blocks a link whose URL holds a secret', () => {
        expect(replayBlockClassFor(`/login/google-oauth2/?next=%2Freset_2fa%2F${USER}%2F${TOKEN}`)).toBe(
            'ph-replay-block'
        )
    })

    it('blocks a social login link from an invite', () => {
        expect(replayBlockClassFor(`/login/google-oauth2/?invite_id=${INVITE}`)).toBe('ph-replay-block')
    })

    it('leaves other links in replay', () => {
        expect(replayBlockClassFor('/login/google-oauth2/?next=%2Fproject%2F1')).toBeUndefined()
    })
})

describe('redactSensitiveUrls', () => {
    it('redacts the event properties', () => {
        const event = redactSensitiveUrls(
            capture({
                properties: {
                    $current_url: RESET_URL,
                    $pathname: `/reset/${USER}/${TOKEN}`,
                    $referrer: INVITE_URL,
                    $session_entry_url: INVITE_URL,
                    $web_vitals_LCP_event: { $current_url: RESET_URL },
                    $elements_chain: `a:attr__href="/signup/${INVITE}"`,
                    kept: 1,
                },
            })
        )

        expect(event?.properties).toEqual({
            $current_url: `https://us.posthog.com/reset/${USER}/:token`,
            $pathname: `/reset/${USER}/:token`,
            $referrer: 'https://us.posthog.com/signup/:id',
            $session_entry_url: 'https://us.posthog.com/signup/:id',
            $web_vitals_LCP_event: { $current_url: `https://us.posthog.com/reset/${USER}/:token` },
            $elements_chain: 'a:attr__href="/signup/:id"',
            kept: 1,
        })
    })

    it('redacts the initial URL person properties', () => {
        const event = redactSensitiveUrls(
            capture({
                $set: { $current_url: INVITE_URL },
                $set_once: { $initial_current_url: RESET_URL, $initial_pathname: `/signup/${INVITE}` },
            })
        )

        expect(event?.$set).toEqual({ $current_url: 'https://us.posthog.com/signup/:id' })
        expect(event?.$set_once).toEqual({
            $initial_current_url: `https://us.posthog.com/reset/${USER}/:token`,
            $initial_pathname: '/signup/:id',
        })
    })

    it('merges the heatmap data of URLs that redact to the same value', () => {
        const event = redactSensitiveUrls(
            capture({
                event: '$$heatmap',
                properties: {
                    $heatmap_data: {
                        [INVITE_URL]: [{ x: 1 }],
                        [`https://us.posthog.com/signup/${OTHER_INVITE}`]: [{ x: 2 }],
                        'https://us.posthog.com/project/1': [{ x: 3 }],
                    },
                },
            })
        )

        expect(event?.properties.$heatmap_data).toEqual({
            'https://us.posthog.com/signup/:id': [{ x: 1 }, { x: 2 }],
            'https://us.posthog.com/project/1': [{ x: 3 }],
        })
    })

    it('redacts messaging hub searches in page URLs and replay meta events', () => {
        const hubUrl = 'https://us.posthog.com/project/2/messaging?section=messages&mq=person%40example.com'
        const redacted = 'https://us.posthog.com/project/2/messaging?:query'

        const pageview = redactSensitiveUrls(capture({ properties: { $current_url: hubUrl, $referrer: hubUrl } }))
        const replay = redactSensitiveUrls(
            capture({
                event: '$snapshot',
                properties: {
                    $snapshot_data: [{ type: 4, data: { href: hubUrl, width: 1, height: 1 }, timestamp: 1 }],
                },
            })
        )

        expect(pageview?.properties).toEqual({ $current_url: redacted, $referrer: redacted })
        expect(replay?.properties.$snapshot_data).toEqual([
            { type: 4, data: { href: redacted, width: 1, height: 1 }, timestamp: 1 },
        ])
    })

    it('redacts the strings in replay snapshots', () => {
        const event = redactSensitiveUrls(
            capture({
                event: '$snapshot',
                properties: {
                    $snapshot_data: [
                        { type: 4, data: { href: INVITE_URL, width: 1, height: 1 }, timestamp: 1 },
                        { type: 5, data: { tag: '$url_changed', payload: { href: RESET_URL } }, timestamp: 2 },
                        {
                            type: 6,
                            data: {
                                plugin: 'rrweb/network@1',
                                payload: {
                                    requests: [
                                        {
                                            name: `https://us.posthog.com/api/reset/${USER}/?token=${TOKEN}`,
                                            responseStatus: 400,
                                        },
                                    ],
                                },
                            },
                            timestamp: 3,
                        },
                    ],
                },
            })
        )

        expect(event?.properties.$snapshot_data).toEqual([
            { type: 4, data: { href: 'https://us.posthog.com/signup/:id', width: 1, height: 1 }, timestamp: 1 },
            {
                type: 5,
                data: { tag: '$url_changed', payload: { href: `https://us.posthog.com/reset/${USER}/:token` } },
                timestamp: 2,
            },
            {
                type: 6,
                data: {
                    plugin: 'rrweb/network@1',
                    payload: {
                        requests: [
                            { name: `https://us.posthog.com/api/reset/${USER}/?token=:token`, responseStatus: 400 },
                        ],
                    },
                },
                timestamp: 3,
            },
        ])
    })

    it('removes the bodies of invite requests from replay snapshots', () => {
        const otherRequest = { name: 'https://us.posthog.com/api/projects/1/insights/', responseBody: '{"results":[]}' }
        const event = redactSensitiveUrls(
            capture({
                event: '$snapshot',
                properties: {
                    $snapshot_data: [
                        {
                            type: 6,
                            data: {
                                plugin: 'rrweb/network@1',
                                payload: {
                                    requests: [
                                        {
                                            name: `https://us.posthog.com/api/signup/${INVITE}/`,
                                            responseBody: JSON.stringify({ id: INVITE }),
                                        },
                                        {
                                            name: 'https://us.posthog.com/api/organizations/@current/invites/',
                                            requestBody: '{"target_email":"someone@example.com"}',
                                            responseBody: JSON.stringify({ results: [{ id: INVITE }] }),
                                        },
                                        otherRequest,
                                    ],
                                },
                            },
                            timestamp: 1,
                        },
                    ],
                },
            })
        )

        const requests = event?.properties.$snapshot_data[0].data.payload.requests
        expect(requests).toEqual([
            {
                name: 'https://us.posthog.com/api/signup/:id/',
                responseBody: REDACTED_BODY,
            },
            {
                name: 'https://us.posthog.com/api/organizations/@current/invites/',
                requestBody: REDACTED_BODY,
                responseBody: REDACTED_BODY,
            },
            otherRequest,
        ])
        expect(requests[2]).toBe(otherRequest)
        expect(JSON.stringify(event)).not.toContain(INVITE)
    })

    it('returns the same event when nothing needs redaction', () => {
        const event = capture({
            event: '$snapshot',
            properties: {
                $current_url: 'https://us.posthog.com/project/1',
                $snapshot_data: [{ type: 4, data: { href: 'https://us.posthog.com/verify_email/' + USER } }],
            },
            $set_once: { $initial_pathname: '/project/1' },
        })

        expect(redactSensitiveUrls(event)).toBe(event)
    })

    it('redacts an object each time it appears', () => {
        const shared = { href: INVITE_URL }
        const event = redactSensitiveUrls(capture({ properties: { first: shared, second: [shared] } }))

        expect(event?.properties).toEqual({
            first: { href: 'https://us.posthog.com/signup/:id' },
            second: [{ href: 'https://us.posthog.com/signup/:id' }],
        })
    })

    it('redacts an object that refers to itself', () => {
        const looped: Record<string, unknown> = { href: INVITE_URL }
        looped.self = looped

        const event = redactSensitiveUrls(capture({ properties: { looped } }))

        expect(event?.properties.looped.href).toBe('https://us.posthog.com/signup/:id')
    })
})
