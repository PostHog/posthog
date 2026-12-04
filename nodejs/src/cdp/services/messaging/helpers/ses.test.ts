import { createSign, generateKeyPairSync } from 'node:crypto'
import { register } from 'prom-client'

import { defaultConfig } from '~/common/config/config'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { FetchResponse, fetch } from '~/common/utils/request'

import { JWT, PosthogJwtAudience } from '../../../utils/jwt-utils'
import { RecipientTokensService } from '../recipient-tokens.service'
import { SesWebhookHandler, nonexistentRecipients, normalizeClickUrl, resolveClickDestination } from './ses'
import { SNS_SIGNING_CERT_CACHE_SIZE } from './sns-envelope'
import { EmailTrackingCodeSigner } from './tracking-code'

jest.mock('~/common/utils/request', () => ({
    ...jest.requireActual('~/common/utils/request'),
    fetch: jest.fn(),
}))

// Hardcoded (not imported) so a change to the header constant fails this test.
const TRACKING_CODE_HEADER = 'X-PostHog-Tracking-Code'

const signer = new EmailTrackingCodeSigner(defaultConfig.ENCRYPTION_SALT_KEYS, 'http://localhost:8010')

const snsSigningKeys = generateKeyPairSync('rsa', { modulusLength: 2048 })
const snsSigningCertPem = snsSigningKeys.publicKey.export({ type: 'spki', format: 'pem' }).toString()

describe('SesWebhookHandler', () => {
    let handler: SesWebhookHandler
    let snsConfirmedSubscriptions: { topicArn: string | null; token: string | null }[]
    let snsAvailable: boolean
    let snsHeldResponses: Map<string, Promise<void>>
    beforeEach(() => {
        handler = new SesWebhookHandler(signer)
        snsConfirmedSubscriptions = []
        snsAvailable = true
        snsHeldResponses = new Map()
        jest.mocked(fetch).mockImplementation(async (url: string): Promise<FetchResponse> => {
            await snsHeldResponses.get(url)
            const { pathname, searchParams } = new URL(url)
            if (snsAvailable && searchParams.get('Action') === 'ConfirmSubscription') {
                snsConfirmedSubscriptions.push({
                    topicArn: searchParams.get('TopicArn'),
                    token: searchParams.get('Token'),
                })
            }
            const body = pathname.endsWith('.pem') ? snsSigningCertPem : ''
            return {
                status: snsAvailable ? 200 : 503,
                headers: {},
                text: () => Promise.resolve(body),
                json: () => Promise.resolve(parseJSON(body)),
                dump: () => Promise.resolve(),
            }
        })
    })

    // Mirrors what the sender writes: the custom header carries the full signed code (including
    // distinct_id, the authoritative source), the SES tag carries the short unsigned code
    // (no distinct_id) as a fallback. The parser prefers the header.
    const baseInvocation = {
        functionId: 'abc123',
        id: 'inv456',
        teamId: 1,
        state: { actionId: 'act789' },
        distinctId: 'user-123',
    } as const

    const baseMail = {
        timestamp: '2025-10-03T12:00:00Z',
        source: 'sender@example.com',
        messageId: 'msg-123',
        destination: ['to@example.com'],
        headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation) }],
        tags: {
            ph_id: [signer.generateShort(baseInvocation)],
        },
    }

    it('parses a raw Open event', async () => {
        const body = [
            {
                eventType: 'Open',
                mail: baseMail,
                open: {
                    ipAddress: '1.2.3.4',
                    userAgent: 'UA',
                    timestamp: '2025-10-03T12:01:00Z',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.body).toEqual({ ok: true })
        expect(result.metrics).toEqual([
            {
                functionId: 'abc123',
                invocationId: 'inv456',
                actionId: 'act789',
                distinctId: 'user-123',
                teamId: '1',
                metricName: 'email_opened',
                properties: { $email_to: 'to@example.com', $email_message_id: 'msg-123' },
                timestamp: '2025-10-03T12:01:00Z',
            },
        ])
    })

    it('includes $email_subject from the SES commonHeaders', async () => {
        const mailWithSubject = { ...baseMail, commonHeaders: { subject: 'Welcome aboard' } }
        const body = [
            {
                eventType: 'Open',
                mail: mailWithSubject,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].properties).toMatchObject({
            $email_to: 'to@example.com',
            $email_subject: 'Welcome aboard',
        })
    })

    it.each([
        ['without linkTags', {}],
        ['with null linkTags', { linkTags: null }],
    ])('parses a raw Click event with link URL %s', async (_name, linkTags) => {
        const body = [
            {
                eventType: 'Click',
                mail: baseMail,
                click: {
                    ipAddress: '1.2.3.4',
                    link: 'https://example.com',
                    userAgent: 'UA',
                    timestamp: '2025-10-03T12:02:00Z',
                    ...linkTags,
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].metricName).toBe('email_link_clicked')
        expect(result.metrics?.[0].distinctId).toBe('user-123')
        expect(result.metrics?.[0].properties).toEqual({
            $email_to: 'to@example.com',
            $email_message_id: 'msg-123',
            $link_url: 'https://example.com',
        })
        expect(result.metrics?.[0].timestamp).toBe('2025-10-03T12:02:00Z')
        expect(result.metrics?.[1].instanceIdOverride).toBe('act789||https://example.com')
    })

    it('unwraps a legacy redirect link and surfaces the SES link tag', async () => {
        const body = [
            {
                eventType: 'Click',
                mail: baseMail,
                click: {
                    link: `http://localhost:8010/public/m/redirect?ph_id=${signer.generate(
                        baseInvocation
                    )}&target=${encodeURIComponent('https://example.com/pricing?a=1')}`,
                    linkTags: { phl: ['2'] },
                    timestamp: '2025-10-03T12:02:00Z',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].properties).toEqual({
            $email_to: 'to@example.com',
            $email_message_id: 'msg-123',
            $link_url: 'https://example.com/pricing?a=1',
            $link_index: '2',
        })
    })

    it('records a click from a sensitive email with only the link origin and no subject', async () => {
        const body = [
            {
                eventType: 'Click',
                mail: {
                    ...baseMail,
                    commonHeaders: { subject: 'Your login code is 482913' },
                    tags: { ...baseMail.tags, ph_sensitive: ['true'] },
                },
                click: {
                    link: 'https://app.posthog.com/reset/Xk3pR9mQ2a?token=s3cret',
                    linkTags: { phl: ['1'] },
                    timestamp: '2025-10-03T12:02:00Z',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.metrics?.[0].properties).toEqual({
            $email_to: 'to@example.com',
            $email_message_id: 'msg-123',
            $link_url: 'https://app.posthog.com',
            $link_index: '1',
        })
        expect(result.metrics?.[1].instanceIdOverride).toEqual('act789|1|https://app.posthog.com')
    })

    describe('a click on a link that carries a preferences token', () => {
        const recipientTokens = new RecipientTokensService(
            defaultConfig.ENCRYPTION_SALT_KEYS,
            'https://app.posthog.com'
        )
        const token = recipientTokens.generatePreferencesToken({ team_id: 1, identifier: 'to@example.com' })
        const preferencesUrl = recipientTokens.generatePreferencesUrl({ team_id: 1, identifier: 'to@example.com' })
        const [header, payload, signature] = token.split('.')
        const unsignedToken = `${header}.${payload}.`
        const escapeEvery = (text: string) =>
            [...text].map((char) => `%${char.charCodeAt(0).toString(16).padStart(2, '0')}`).join('')
        const otherAudienceToken = new JWT(defaultConfig.ENCRYPTION_SALT_KEYS).sign(
            { team_id: 1 },
            PosthogJwtAudience.WORKFLOW_MESSAGE_OPT_OUT
        )
        const clickedLink = async (link: string) => {
            const result = await handler.handleWebhook({
                body: [{ eventType: 'Click', mail: baseMail, click: { link, timestamp: '2025-10-03T12:02:00Z' } }],
                headers: {},
            })
            const metric = (name: string) => result.metrics?.find(({ metricName }) => metricName === name)
            return {
                recorded: metric('email_link_clicked')?.properties?.$link_url,
                perLinkKey: metric('email_link_clicked_by_link')?.instanceIdOverride,
            }
        }

        it.each([
            { case: 'the preferences page', link: preferencesUrl, origin: 'https://app.posthog.com' },
            {
                case: 'the one-click unsubscribe link',
                link: recipientTokens.generateOneClickUnsubscribeUrl({ team_id: 1, identifier: 'to@example.com' }),
                origin: 'https://app.posthog.com',
            },
            {
                case: 'a site url with a path',
                link: `https://example.com/posthog/messaging-preferences/${token}/`,
                origin: 'https://example.com',
            },
            {
                case: 'a customer redirect with the link encoded in its query',
                link: `https://go.example.com/out?to=${encodeURIComponent(preferencesUrl)}`,
                origin: 'https://go.example.com',
            },
            {
                case: 'a link with every character escaped',
                link: `https://go.example.com/out?to=${escapeEvery(preferencesUrl)}`,
                origin: 'https://go.example.com',
            },
            {
                case: 'a link with every character escaped twice',
                link: `https://go.example.com/out?to=${escapeEvery(escapeEvery(preferencesUrl))}`,
                origin: 'https://go.example.com',
            },
            {
                case: 'a legacy tracking redirect',
                link: `http://localhost:8010/public/m/redirect?ph_id=x&target=${encodeURIComponent(preferencesUrl)}`,
                origin: 'https://app.posthog.com',
            },
            {
                case: 'a token without its header',
                link: `https://example.com/p/${payload}.${signature}/`,
                origin: 'https://example.com',
            },
            {
                case: 'a token with a damaged header',
                link: `https://example.com/p/%C3%A9.${payload}.${signature}/`,
                origin: 'https://example.com',
            },
            {
                case: 'the token in a fragment',
                link: `https://example.com/manage#${token}`,
                origin: 'https://example.com',
            },
            {
                case: 'a tab and a newline inside the token',
                link: `https://example.com/p/${header}.${payload.slice(0, 8)}\t${payload.slice(8, 20)}\n${payload.slice(20)}.${signature}/`,
                origin: 'https://example.com',
            },
            {
                case: 'encoded control characters inside the token',
                link: `https://example.com/p/${header}.${payload.slice(0, 10)}%0D%0A${payload.slice(10)}.${signature}/`,
                origin: 'https://example.com',
            },
        ])('records only the origin for $case', async ({ link, origin }) => {
            const { recorded, perLinkKey } = await clickedLink(link)
            expect(recorded).toEqual(origin)
            expect(perLinkKey).toEqual(expect.any(String))
            expect(perLinkKey).not.toContain(payload.slice(0, 16))
            expect(perLinkKey).not.toContain(signature.slice(0, 16))
        })

        it('keeps a click on the preferences page in the per-link bucket it had before', async () => {
            expect((await clickedLink(preferencesUrl)).perLinkKey).toEqual(
                'act789||https://app.posthog.com/messaging-preferences/*'
            )
        })

        it.each([
            { case: 'a customer page under the same path', link: 'https://example.com/messaging-preferences/settings' },
            { case: 'a token for another purpose', link: `https://example.com/opt-out/${otherAudienceToken}` },
            { case: 'a preferences token without its signature', link: `https://example.com/p/${unsignedToken}` },
            { case: 'a long run of escapes', link: `https://example.com/?q=${'%25'.repeat(50_000)}` },
            { case: 'a long run of dots', link: `https://example.com/?q=${'eyJ.'.repeat(50_000)}` },
        ])('records the whole link for $case', async ({ link }) => {
            expect((await clickedLink(link)).recorded).toEqual(link)
        })
    })

    it('emits a per-link companion metric keyed by action, link index and normalized url', async () => {
        const body = [
            {
                eventType: 'Click',
                mail: baseMail,
                click: {
                    link: 'https://example.com/pricing/?utm_content=hero&uid=abc',
                    linkTags: { phl: ['3'] },
                    timestamp: '2025-10-03T12:02:00Z',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        // The rollup keeps its own name so existing totals and trends can't double-count the
        // per-link row, and the query string is dropped so per-recipient values don't fragment it.
        expect(result.metrics?.map((m) => [m.metricName, m.instanceIdOverride])).toEqual([
            ['email_link_clicked', undefined],
            ['email_link_clicked_by_link', 'act789|3|https://example.com/pricing'],
        ])
    })

    it('skips the per-link metric when the send has no action id', async () => {
        const noActionInvocation = { functionId: 'abc123', id: 'inv456', teamId: 1 } as const
        const body = [
            {
                eventType: 'Click',
                mail: {
                    ...baseMail,
                    headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(noActionInvocation) }],
                    tags: undefined,
                },
                click: { link: 'https://example.com/a', timestamp: '2025-10-03T12:02:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        // Without an action id the key would fall back to the invocation id, producing one row per
        // send per link instead of an aggregate.
        expect(result.metrics?.map((m) => m.metricName)).toEqual(['email_link_clicked'])
    })

    describe('normalizeClickUrl', () => {
        it.each([
            ['drops the query string', 'https://example.com/a?b=1', 'https://example.com/a'],
            ['drops the fragment', 'https://example.com/a#top', 'https://example.com/a'],
            ['drops a trailing slash', 'https://example.com/a/', 'https://example.com/a'],
            ['keeps the path', 'https://example.com/a/b/c', 'https://example.com/a/b/c'],
            ['passes through a hostless scheme', 'mailto:x', 'mailto:x'],
            ['passes through an unparseable link', 'not a url', 'not a url'],
        ])('%s', (_name, link, expected) => {
            expect(normalizeClickUrl(link)).toBe(expected)
        })

        // Per-recipient tokens in the path would otherwise land in the metrics sort key, making its
        // cardinality scale with audience size and putting recipient secrets in a team-readable store.
        it.each([
            [
                'a uuid',
                'https://example.com/verify/123e4567-e89b-12d3-a456-426614174000',
                'https://example.com/verify/*',
            ],
            [
                'a long hex digest',
                'https://example.com/unsubscribe/a1b2c3d4e5f6a7b8',
                'https://example.com/unsubscribe/*',
            ],
            ['a bare numeric id', 'https://example.com/users/1234567', 'https://example.com/users/*'],
            [
                'a long opaque token',
                'https://example.com/magic/AbCdEfGhIjKlMnOpQrStUvWx',
                'https://example.com/magic/*',
            ],
            [
                'a dot-separated jwt',
                'https://example.com/reset/eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.dBjftJeZ4CV',
                'https://example.com/reset/*',
            ],
            [
                'a percent-encoded token',
                'https://example.com/verify/%31%32%33e4567-e89b-12d3-a456-426614174000',
                'https://example.com/verify/*',
            ],
            ['a mixed-case token', 'https://example.com/m/aB3xK9mZq2LpW7fT', 'https://example.com/m/*'],
            [
                'a token carrying base64url separators',
                'https://example.com/m/aB3-xK9_mZq2LpW7fT5vN8cR1jH4gY6s',
                'https://example.com/m/*',
            ],
        ])('redacts %s from the path', (_name, link, expected) => {
            expect(normalizeClickUrl(link)).toBe(expected)
        })

        // Over-redacting empties the breakdown of the very thing it exists to show, so slugs long
        // enough to resemble a token have to survive.
        it.each([
            ['a hyphenated slug', 'https://example.com/blog/how-to-set-up-feature-flags'],
            ['a title-cased slug', 'https://example.com/blog/Getting-Started-With-PostHog'],
            ['an unbroken lowercase word', 'https://example.com/docs/gettingstartedguide'],
            ['a dated filename', 'https://example.com/files/annual-report-2026.pdf'],
            ['a short path word', 'https://example.com/pricing/enterprise-plan'],
        ])('keeps %s', (_name, link) => {
            expect(normalizeClickUrl(link)).toBe(link)
        })

        it('caps the length so a long url cannot bloat the metrics sort key', () => {
            // Many short segments, because a single long segment is collapsed by the redaction above
            // and would never reach the cap.
            expect(normalizeClickUrl(`https://example.com/${'ab/'.repeat(100)}`)).toHaveLength(200)
        })
    })

    describe('resolveClickDestination', () => {
        it.each([
            ['a destination link is passed through', 'https://example.com/x?a=1', 'https://example.com/x?a=1'],
            [
                'a redirect wrapper resolves to its target',
                'https://webhooks.us.posthog.com/public/m/redirect?ph_id=abc.def&target=https%3A%2F%2Fexample.com%2Fx',
                'https://example.com/x',
            ],
            [
                'a redirect wrapper with no target falls back to the raw link',
                'https://webhooks.us.posthog.com/public/m/redirect?ph_id=abc.def',
                'https://webhooks.us.posthog.com/public/m/redirect?ph_id=abc.def',
            ],
            ['an unparseable link is passed through', 'not a url', 'not a url'],
            [
                'the workflow run tag is dropped',
                'https://example.com/x?a=1&ph_workflow_run=run-1#top',
                'https://example.com/x?a=1#top',
            ],
            [
                'a leading workflow run tag is dropped',
                'https://example.com/x?ph_workflow_run=run-1&a=1',
                'https://example.com/x?a=1',
            ],
            [
                'a lone workflow run tag is dropped',
                'https://example.com/x?ph_workflow_run=run-1',
                'https://example.com/x',
            ],
            [
                'adjacent workflow run tags are all dropped',
                'https://example.com/x?ph_workflow_run=old-1&ph_workflow_run=old-2&a=1',
                'https://example.com/x?a=1',
            ],
            [
                'a run tag inside the fragment is kept',
                'https://example.com/#/page?ph_workflow_run=x&view=full',
                'https://example.com/#/page?ph_workflow_run=x&view=full',
            ],
        ])('%s', (_name, link, expected) => {
            expect(resolveClickDestination(link)).toBe(expected)
        })
    })

    it('parses tracking code from header only when SES tag is absent', async () => {
        // Simulates a future state where the EmailTag backwards-compat carrier has been removed.
        const headerOnlyMail = {
            ...baseMail,
            tags: undefined,
        }
        const body = [
            {
                eventType: 'Open',
                mail: headerOnlyMail,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].functionId).toBe('abc123')
        expect(result.metrics?.[0].invocationId).toBe('inv456')
        expect(result.metrics?.[0].distinctId).toBe('user-123')
    })

    it('falls back to SES tag when the custom header is absent (in-flight backwards compat)', async () => {
        // Simulates a webhook for a message sent before the header carrier was rolled out,
        // or arriving from an environment where IncludeOriginalHeaders is not yet enabled
        // on the SES configuration set. The tag still carries the (pre-distinct_id) shape.
        const tagOnlyMail = {
            ...baseMail,
            headers: undefined,
        }
        const body = [
            {
                eventType: 'Open',
                mail: tagOnlyMail,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].functionId).toBe('abc123')
        expect(result.metrics?.[0].invocationId).toBe('inv456')
        // distinct_id is omitted because the short tag carrier doesn't include it.
        expect(result.metrics?.[0].distinctId).toBeUndefined()
    })

    it('prefers the custom header over the SES tag when both are present', async () => {
        // Header carries the canonical (full) code; tag carries the short code as a fallback.
        // The parser must read from the header so distinct_id is recovered.
        const result = await handler.handleWebhook({
            body: [
                {
                    eventType: 'Open',
                    mail: baseMail,
                    open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
                },
            ],
            headers: {},
        })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].distinctId).toBe('user-123')
    })

    it('skips Send events (email_sent is recorded synchronously, not from webhooks)', async () => {
        const body = [{ eventType: 'Send', mail: baseMail }]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics).toHaveLength(0)
    })

    it('parses the signed code from the header when the SES tag is absent', async () => {
        const headerOnlyMail = { ...baseMail, tags: undefined }
        const body = [
            {
                eventType: 'Open',
                mail: headerOnlyMail,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0]).toMatchObject({ functionId: 'abc123', invocationId: 'inv456' })
    })

    it('falls back to the SES tag when the custom header is absent (in-flight backwards compat)', async () => {
        const tagOnlyMail = { ...baseMail, headers: undefined }
        const body = [
            {
                eventType: 'Open',
                mail: tagOnlyMail,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0]).toMatchObject({ functionId: 'abc123', invocationId: 'inv456' })
    })

    // The `if (metricName && !isTest)` guard applies to every metric-emitting event type, so
    // suppression must hold for all of them — not just Delivery.
    it.each([
        ['Open', { open: { timestamp: 't' } }],
        ['Click', { click: { link: 'l', timestamp: 't' } }],
        ['Delivery', { delivery: { timestamp: 't' } }],
    ])('skips metrics for test sends on a %s event (isTest tracking code)', async (eventType, eventFields) => {
        const testMail = {
            ...baseMail,
            // isTest rides on the signed header code (preferred by the webhook); the short tag
            // code stays legacy-shaped without it.
            headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation, true) }],
            tags: { ph_id: [signer.generateShort(baseInvocation)] },
        }
        const body = [{ eventType, mail: testMail, ...eventFields }]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics).toEqual([])
    })

    it('does not suppress recipients on a permanent bounce for test sends', async () => {
        // Editor "Run test" traffic must not be able to suppress a production address just by
        // targeting a bad recipient — the isTest gate on suppressionAllowed blocks the write.
        const testMail = {
            ...baseMail,
            // isTest rides on the signed header code (preferred by the webhook); the short tag
            // code stays legacy-shaped without it.
            headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation, true) }],
            tags: { ph_id: [signer.generateShort(baseInvocation)] },
        }
        const body = [
            {
                eventType: 'Bounce',
                mail: testMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [
                        { emailAddress: 'to@example.com', action: 'failed', status: '5.1.1', diagnosticCode: 'bad' },
                    ],
                    timestamp: '2025-10-03T12:04:00Z',
                    reportingMTA: 'mta',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.metrics).toEqual([])
        expect(result.logEntries).toEqual([])
        expect(result.hardBounceRecipients).toEqual([])
    })

    it.each([
        [
            'Transient bounce',
            {
                eventType: 'Bounce',
                bounce: {
                    bounceType: 'Transient',
                    bouncedRecipients: [{ emailAddress: 'to@example.com', diagnosticCode: 'temp' }],
                    timestamp: '2025-10-03T12:04:00Z',
                },
            },
            'transientBounceRecipients' as const,
        ],
        [
            'Delivery',
            {
                eventType: 'Delivery',
                delivery: { timestamp: '2025-10-03T12:04:00Z', recipients: ['to@example.com'] },
            },
            'deliveredRecipients' as const,
        ],
        [
            'Complaint',
            {
                eventType: 'Complaint',
                complaint: {
                    complainedRecipients: [{ emailAddress: 'to@example.com' }],
                    timestamp: '2025-10-03T12:05:00Z',
                },
            },
            'complainedRecipients' as const,
        ],
    ])('does not populate %s suppression writes for test sends', async (_label, eventFields, arrayKey) => {
        // Same guarantee as the permanent-bounce test above but for the other state-changing
        // events: a "Run test" from the editor must not push into the suppression counter
        // (transient), reset it (delivery), or suppress outright (complaint), which could
        // otherwise perturb production suppression state.
        const testMail = {
            ...baseMail,
            headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation, true) }],
            tags: { ph_id: [signer.generateShort(baseInvocation)] },
        }
        const result = await handler.handleWebhook({ body: [{ mail: testMail, ...eventFields }], headers: {} })
        expect(result[arrayKey]).toEqual([])
    })

    it('parses a raw Delivery event', async () => {
        const body = [
            {
                eventType: 'Delivery',
                mail: baseMail,
                delivery: { timestamp: '2025-10-03T12:03:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics).toEqual([
            {
                functionId: 'abc123',
                invocationId: 'inv456',
                actionId: 'act789',
                distinctId: 'user-123',
                teamId: '1',
                metricName: 'email_delivered',
                properties: { $email_to: 'to@example.com', $email_message_id: 'msg-123' },
                timestamp: '2025-10-03T12:03:00Z',
            },
        ])
    })

    it.each([
        ['mail has no To header', { subject: 'Hi' }, ['to@example.com']],
        ['mail names no address in its To header', { to: ['"Jane Doe"'] }, ['to@example.com']],
        ['delivery names no recipients', { to: ['to@example.com'] }, undefined],
    ])('records email_delivered for a Delivery whose %s', async (_desc, commonHeaders, recipients) => {
        const body = [
            {
                eventType: 'Delivery',
                mail: { ...baseMail, commonHeaders },
                delivery: { timestamp: '2025-10-03T12:03:00Z', recipients },
            },
        ]

        const result = await handler.handleWebhook({ body, headers: {} })

        expect(result.metrics?.filter((m) => m.metricName === 'email_delivered')).toHaveLength(1)
    })

    describe('a send with cc and bcc set', () => {
        const ccMail = {
            ...baseMail,
            destination: ['to@example.com', 'cc@example.com', 'bcc@example.com'],
            commonHeaders: { to: ['"Jane Doe" <To@Example.com>'], cc: ['cc@example.com'] },
        }
        const deliveries = (recipientsPerRecord: string[][]) =>
            recipientsPerRecord.map((recipients) => ({
                eventType: 'Delivery',
                mail: ccMail,
                delivery: { timestamp: '2025-10-03T12:03:00Z', recipients },
            }))

        it.each([
            [
                'a cc and a bcc copy, each in its own record',
                [['to@example.com'], ['cc@example.com'], ['bcc@example.com']],
                1,
            ],
            ['the To and a cc address in one record', [['to@example.com', 'cc@example.com']], 1],
            ['only the cc copy', [['cc@example.com']], 0],
        ])('records email_delivered only for the To copy, given %s', async (_desc, recipientsPerRecord, delivered) => {
            const result = await handler.handleWebhook({ body: deliveries(recipientsPerRecord), headers: {} })

            expect(result.metrics?.filter((m) => m.metricName === 'email_delivered')).toHaveLength(delivered)
        })

        it('resets suppression for every address it reached', async () => {
            const result = await handler.handleWebhook({
                body: deliveries([['to@example.com'], ['cc@example.com'], ['bcc@example.com']]),
                headers: {},
            })

            expect(result.deliveredRecipients?.flatMap((d) => d.emailAddresses)).toEqual([
                'to@example.com',
                'cc@example.com',
                'bcc@example.com',
            ])
        })
    })

    describe('SES delivery processing time metric', () => {
        const allowedTopic = 'arn:aws:sns:us-east-1:123456789012:allowed-topic'
        const trustedHandler = new SesWebhookHandler(signer, [allowedTopic])
        const confirmedMail = {
            ...baseMail,
            destination: ['to@example.com'],
            commonHeaders: { to: ['to@example.com'] },
        }
        const confirmedDelivery = (processingTimeMillis?: number) => ({
            timestamp: '2025-10-03T12:03:00Z',
            recipients: ['to@example.com'],
            ...(processingTimeMillis !== undefined ? { processingTimeMillis } : {}),
        })
        const snsNotification = (record: object) => ({
            Type: 'Notification',
            MessageId: 'sns-msg-1',
            TopicArn: allowedTopic,
            Message: JSON.stringify(record),
            Timestamp: '2025-10-03T12:10:00Z',
            SignatureVersion: '1',
            Signature: 'stubbed',
            SigningCertURL: 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem',
        })

        const processingTimeMetric = async (
            source: 'transactional_api' | 'workflow'
        ): Promise<{ count: number; sum: number }> => {
            const metric = await register.getSingleMetric('cdp_email_ses_processing_time_ms')?.get()
            const values: { labels: Partial<Record<string, string | number>>; value: number; metricName?: string }[] =
                metric?.values ?? []
            const find = (metricName: string): number =>
                values.find((v) => v.metricName === metricName && v.labels.source === source)?.value ?? 0
            return {
                count: find('cdp_email_ses_processing_time_ms_count'),
                sum: find('cdp_email_ses_processing_time_ms_sum'),
            }
        }

        it.each([
            [
                'transactional delivery',
                { ...confirmedMail, tags: { ...confirmedMail.tags, ph_email_status: ['true'] } },
                confirmedDelivery(185),
                185,
                'transactional_api',
            ],
            ['workflow delivery', confirmedMail, confirmedDelivery(420), 420, 'workflow'],
            [
                'zero-millisecond delivery',
                { ...confirmedMail, tags: { ...confirmedMail.tags, ph_email_status: ['true'] } },
                confirmedDelivery(0),
                0,
                'transactional_api',
            ],
            [
                'primary delivery with significant leading whitespace in a quoted local part',
                {
                    ...confirmedMail,
                    destination: ['" jo"@example.com', 'jo@example.com'],
                    commonHeaders: { to: ['Jo <" jo"@example.com>'], cc: ['jo@example.com'] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                { timestamp: '2025-10-03T12:03:00Z', recipients: ['" jo"@example.com'], processingTimeMillis: 95 },
                95,
                'transactional_api',
            ],
            [
                'primary delivery with a long display name on To',
                {
                    ...confirmedMail,
                    destination: ['to@example.com'],
                    commonHeaders: { to: [`"${'A'.repeat(520)}" <to@example.com>`] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                confirmedDelivery(110),
                110,
                'transactional_api',
            ],
            [
                'primary delivery to a bare quoted local part with trailing whitespace',
                {
                    ...confirmedMail,
                    destination: ['"jo "@example.com'],
                    commonHeaders: { to: ['"jo "@example.com'] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                { timestamp: '2025-10-03T12:03:00Z', recipients: ['"jo "@example.com'], processingTimeMillis: 130 },
                130,
                'transactional_api',
            ],
        ] as const)(
            'observes cdp_email_ses_processing_time_ms for a %s',
            async (_desc, mail, delivery, processingTimeMillis, source) => {
                const before = await processingTimeMetric(source)
                const result = await trustedHandler.handleWebhook({
                    body: snsNotification({
                        eventType: 'Delivery',
                        mail,
                        delivery,
                    }),
                    headers: {},
                    verifySignature: false,
                })

                expect(result.status).toBe(200)
                const after = await processingTimeMetric(source)
                expect(after.count).toBe(before.count + 1)
                expect(after.sum).toBe(before.sum + processingTimeMillis)
            }
        )

        it.each([
            ['processingTimeMillis is absent', trustedHandler, true, confirmedMail, confirmedDelivery()],
            ['processingTimeMillis is negative', trustedHandler, true, confirmedMail, confirmedDelivery(-5)],
            [
                'the send is a test send',
                trustedHandler,
                true,
                {
                    ...confirmedMail,
                    headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation, true) }],
                },
                confirmedDelivery(150),
            ],
            [
                'attribution fell back to the unsigned ph_id tag without the signed header',
                trustedHandler,
                true,
                {
                    ...confirmedMail,
                    headers: [],
                    tags: { ...confirmedMail.tags, ph_id: [signer.generateShort(baseInvocation)] },
                },
                confirmedDelivery(150),
            ],
            [
                'the delivery reached only a cc recipient',
                trustedHandler,
                true,
                {
                    ...confirmedMail,
                    destination: ['to@example.com', 'cc@example.com'],
                    commonHeaders: { to: ['to@example.com'], cc: ['cc@example.com'] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                { timestamp: '2025-10-03T12:03:00Z', recipients: ['cc@example.com'], processingTimeMillis: 150 },
            ],
            [
                'a cc delivery matches only after stripping significant leading local-part whitespace from the To header',
                trustedHandler,
                true,
                {
                    ...confirmedMail,
                    destination: ['" jo"@example.com', 'jo@example.com'],
                    commonHeaders: { to: ['Jo <" jo"@example.com>'], cc: ['jo@example.com'] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                { timestamp: '2025-10-03T12:03:00Z', recipients: ['jo@example.com'], processingTimeMillis: 150 },
            ],
            [
                'a cc delivery differs from the To address in local-part case',
                trustedHandler,
                true,
                {
                    ...confirmedMail,
                    destination: ['Jo@example.com', 'jo@example.com'],
                    commonHeaders: { to: ['Jo@example.com'], cc: ['jo@example.com'] },
                    tags: { ...confirmedMail.tags, ph_email_status: ['true'] },
                },
                { timestamp: '2025-10-03T12:03:00Z', recipients: ['jo@example.com'], processingTimeMillis: 150 },
            ],
            [
                'the notification omits the To header',
                trustedHandler,
                true,
                { ...confirmedMail, commonHeaders: {} },
                confirmedDelivery(150),
            ],
            [
                'the handler has no SNS topic allowlist',
                new SesWebhookHandler(signer, []),
                true,
                { ...confirmedMail, tags: { ...confirmedMail.tags, ph_email_status: ['true'] } },
                confirmedDelivery(150),
            ],
            [
                'the delivery arrives outside an SNS envelope',
                trustedHandler,
                false,
                { ...confirmedMail, tags: { ...confirmedMail.tags, ph_email_status: ['true'] } },
                confirmedDelivery(150),
            ],
        ])(
            'does not observe cdp_email_ses_processing_time_ms when %s',
            async (_desc, activeHandler, enveloped, mail, delivery) => {
                const transactionalBefore = await processingTimeMetric('transactional_api')
                const workflowBefore = await processingTimeMetric('workflow')
                const record = { eventType: 'Delivery', mail, delivery }

                const result = await activeHandler.handleWebhook({
                    body: enveloped ? snsNotification(record) : [record],
                    headers: {},
                    verifySignature: false,
                })

                expect(result.status).toBe(200)
                expect(await processingTimeMetric('transactional_api')).toEqual(transactionalBefore)
                expect(await processingTimeMetric('workflow')).toEqual(workflowBefore)
            }
        )
    })

    it('parses a raw Bounce event and surfaces permanent bounces for suppression', async () => {
        const body = [
            {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [
                        { emailAddress: 'to@example.com', action: 'failed', status: '5.1.1', diagnosticCode: 'bad' },
                    ],
                    timestamp: '2025-10-03T12:04:00Z',
                    reportingMTA: 'mta',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        // Hard bounces emit both the catch-all metric and the AWS-comparable hard-only one
        expect(result.metrics?.map((m) => m.metricName)).toEqual(['email_bounced', 'email_bounced_hard'])
        expect(result.metrics?.[0].distinctId).toBe('user-123')
        // Without this the engagement event says only "bounced", and a sender cannot tell a dead
        // address from a full mailbox.
        expect(result.metrics?.[0].properties).toMatchObject({ $bounce_type: 'hard' })
        expect(result.hardBounceRecipients).toEqual([
            { teamId: '1', emailAddresses: ['to@example.com'], diagnostic: 'bad' },
        ])
        expect(result.transientBounceRecipients).toEqual([])
    })

    it('surfaces transient bounces for the soft-bounce counter, not the hard-bounce list', async () => {
        const body = [
            {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Transient',
                    bouncedRecipients: [
                        { emailAddress: 'to@example.com', action: 'failed', status: '4.1.1', diagnosticCode: 'temp' },
                    ],
                    timestamp: '2025-10-03T12:04:00Z',
                    reportingMTA: 'mta',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        // Transient bounces must NOT emit email_bounced_hard — AWS's account rate excludes them
        expect(result.metrics?.map((m) => m.metricName)).toEqual(['email_bounced', 'email_bounced_transient'])
        expect(result.metrics?.[0].distinctId).toBe('user-123')
        // A transient bounce reported as hard would read as a dead address and understate recovery.
        expect(result.metrics?.[0].properties).toMatchObject({ $bounce_type: 'soft' })
        expect(result.hardBounceRecipients).toEqual([])
        expect(result.transientBounceRecipients).toEqual([
            {
                teamId: '1',
                emailAddresses: ['to@example.com'],
                diagnostic: 'temp',
                bounceTimestamp: '2025-10-03T12:04:00Z',
            },
        ])
    })

    it('surfaces delivered recipients so the suppression counter can reset', async () => {
        const body = [
            {
                eventType: 'Delivery',
                mail: { ...baseMail, destination: ['"Recipient Name" <to@example.com>', '"\\"jo\\""@example.com'] },
                delivery: {
                    timestamp: '2025-10-03T12:04:00Z',
                    recipients: ['"Recipient Name" <to@example.com>', '"\\"jo\\""@example.com'],
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.deliveredRecipients).toEqual([
            {
                teamId: '1',
                emailAddresses: ['to@example.com', '"jo"@example.com'],
                timestamp: '2025-10-03T12:04:00Z',
            },
        ])
        expect(result.transientBounceRecipients).toEqual([])
    })

    it('rejects raw (non-SNS) deliveries when signature verification is required', async () => {
        const body = [
            {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [
                        {
                            emailAddress: 'victim@example.com',
                            action: 'failed',
                            status: '5.1.1',
                            diagnosticCode: 'bad',
                        },
                    ],
                    timestamp: '2025-10-03T12:04:00Z',
                    reportingMTA: 'mta',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {}, verifySignature: true })
        expect(result.status).toBe(403)
        expect(result.hardBounceRecipients).toBeUndefined()
    })

    it.each([
        // A registered spam complaint surfaces the recipient for suppression.
        {
            feedbackType: 'abuse',
            expectedRecipients: [{ teamId: '1', emailAddresses: ['to@example.com'], feedbackType: 'abuse' }],
        },
        // "not-spam" is a correction, not a complaint, so the recipient must not be suppressed. The
        // metric still counts the event.
        { feedbackType: 'not-spam', expectedRecipients: [] },
    ])(
        'parses a raw Complaint event with feedback type "$feedbackType" and surfaces the right recipients',
        async ({ feedbackType, expectedRecipients }) => {
            const body = [
                {
                    eventType: 'Complaint',
                    mail: baseMail,
                    complaint: {
                        complainedRecipients: [{ emailAddress: 'to@example.com' }],
                        timestamp: '2025-10-03T12:05:00Z',
                        complaintFeedbackType: feedbackType,
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.status).toBe(200)
            expect(result.metrics?.[0].metricName).toBe('email_blocked')
            expect(result.metrics?.[0].distinctId).toBe('user-123')
            expect(result.metrics?.[0].properties).toMatchObject({ $complaint_feedback_type: feedbackType })
            expect(result.complainedRecipients).toEqual(expectedRecipients)
        }
    )

    it.each([
        [
            'Permanent bounce',
            'hardBounceRecipients' as const,
            (emailAddresses: string[]) => ({
                eventType: 'Bounce',
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: emailAddresses.map((emailAddress) => ({ emailAddress, status: '5.1.1' })),
                    timestamp: '2025-10-03T12:04:00Z',
                },
            }),
        ],
        [
            'Transient bounce',
            'transientBounceRecipients' as const,
            (emailAddresses: string[]) => ({
                eventType: 'Bounce',
                bounce: {
                    bounceType: 'Transient',
                    bouncedRecipients: emailAddresses.map((emailAddress) => ({ emailAddress, status: '4.2.2' })),
                    timestamp: '2025-10-03T12:04:00Z',
                },
            }),
        ],
        [
            'Complaint',
            'complainedRecipients' as const,
            (emailAddresses: string[]) => ({
                eventType: 'Complaint',
                complaint: {
                    complainedRecipients: emailAddresses.map((emailAddress) => ({ emailAddress })),
                    timestamp: '2025-10-03T12:05:00Z',
                },
            }),
        ],
    ])('keeps only sent-to recipients of a %s for suppression', async (_label, arrayKey, buildEvent) => {
        // The send passes a display name with the address, so the destination entry can carry it too.
        const mail = {
            ...baseMail,
            destination: [
                '"Recipient Name" <to@example.com>',
                'jo@example.com',
                '"Hidden" <"x<victim@example.net>"@example.org>',
                '"Recipient" <"a>b"@example.com>',
                '"Padded" <" pad"@example.com>',
                '"Cut" <"x<cut"@example.com>',
            ],
        }
        const body = [
            { mail, ...buildEvent(['"Recipient Name" <TO@example.com>', 'not-sent-to@example.org']) },
            {
                mail,
                ...buildEvent([
                    'not-sent-to@example.org',
                    'to@example.com, not-sent-to@example.org',
                    '"\\"jo\\""@example.com',
                    `"${'x'.repeat(1100)}" <to@example.com>`,
                    'victim@example.net',
                    '"Hidden" <"x<victim@example.net>"@example.org>',
                    '"Recipient" <"a>b"@example.com>',
                    '"Padded" <" pad"@example.com>',
                    '" pad"@example.com',
                    '"Cut" <"x<cut"@example.com>',
                ]),
            },
        ]
        // Other tests in the process add to the counter, so read it as a delta.
        const notSentToCount = async (): Promise<number> => {
            const metric = await register.getSingleMetric('email_tracking_recipients_not_sent_to_total')!.get()
            return metric.values.find((v) => v.labels.event_type === body[0].eventType)?.value ?? 0
        }
        const countBefore = await notSentToCount()

        const result = await handler.handleWebhook({ body, headers: {} })

        expect(result[arrayKey]).toEqual([expect.objectContaining({ teamId: '1', emailAddresses: ['TO@example.com'] })])
        expect((await notSentToCount()) - countBefore).toBe(11)
    })

    it('keeps a bare bounce report for a sent-to entry with a long display name', async () => {
        const body = [
            {
                eventType: 'Bounce',
                mail: { ...baseMail, destination: [`"${'\u4e2d'.repeat(600)}" <to@example.com>`] },
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress: 'to@example.com', status: '5.1.1' }],
                    timestamp: '2025-10-03T12:04:00Z',
                },
            },
        ]

        const result = await handler.handleWebhook({ body, headers: {} })

        expect(result.hardBounceRecipients).toEqual([
            expect.objectContaining({ teamId: '1', emailAddresses: ['to@example.com'] }),
        ])
    })

    it.each([
        ['bare', '"t "@example.com'],
        ['named', '"Trail" <"t "@example.com>'],
    ])(
        'keeps a %s bounce report for a sent-to mailbox whose quoted local part ends in a space',
        async (_desc, entry) => {
            const body = [
                {
                    eventType: 'Bounce',
                    mail: { ...baseMail, destination: ['"Trail" <"t "@example.com>'] },
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [{ emailAddress: entry, status: '5.1.1' }],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
            ]

            const result = await handler.handleWebhook({ body, headers: {} })

            expect(result.hardBounceRecipients).toEqual([
                expect.objectContaining({ teamId: '1', emailAddresses: ['t @example.com'] }),
            ])
        }
    )

    it('resets no suppression for a Delivery that names no recipients', async () => {
        const body = [
            {
                eventType: 'Delivery',
                mail: { ...baseMail, destination: ['to@example.com', '"Other" <other@example.com>'] },
                delivery: { timestamp: '2025-10-03T12:04:00Z' },
            },
        ]

        const result = await handler.handleWebhook({ body, headers: {} })

        expect(result.deliveredRecipients).toEqual([])
    })

    it('returns 200, no metrics and no logged payload if tracking code is missing from both carriers', async () => {
        const logSpies = (['info', 'warn', 'error'] as const).map((level) => jest.spyOn(logger, level))
        const body = [
            {
                eventType: 'Click',
                mail: {
                    ...baseMail,
                    commonHeaders: { subject: 'Your login code is 482913' },
                    tags: { ph_sensitive: ['true'] },
                    headers: [],
                },
                click: {
                    link: 'https://app.example.com/reset?token=s3cret',
                    timestamp: '2025-10-03T12:01:00Z',
                },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics).toEqual([])
        const logged = JSON.stringify(logSpies.flatMap((spy) => spy.mock.calls))
        expect(logged).not.toContain('s3cret')
        expect(logged).not.toContain('482913')
        logSpies.forEach((spy) => spy.mockRestore())
    })

    it('labels a dropped record "missing" when no code is present and "invalid" when it is present but unparseable', async () => {
        // Read the specific label combination as a delta, so accumulation from other tests in the
        // process cannot make this assertion flaky.
        const droppedCount = async (reason: string): Promise<number> => {
            const metric = await register.getSingleMetric('email_tracking_unattributed_total')!.get()
            return metric.values.find((v) => v.labels.event_type === 'Open' && v.labels.reason === reason)?.value ?? 0
        }
        const missingBefore = await droppedCount('missing')
        const invalidBefore = await droppedCount('invalid')

        const open = { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' }
        const body = [
            // Neither carrier holds a value: the code is missing.
            { eventType: 'Open', mail: { ...baseMail, tags: {}, headers: [] }, open },
            // A signed header is present but its signature no longer verifies (e.g. after a signing
            // key rotated out): the code is present but invalid, and this incident must not read as a
            // carrier loss.
            {
                eventType: 'Open',
                mail: {
                    ...baseMail,
                    tags: {},
                    headers: [{ name: TRACKING_CODE_HEADER, value: 'stale-payload.badsignature' }],
                },
                open,
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(await droppedCount('missing')).toBe(missingBefore + 1)
        expect(await droppedCount('invalid')).toBe(invalidBefore + 1)
    })

    // Real SNS SubscriptionConfirmation shape: SubscribeURL is a top-level envelope field and
    // Message is human-readable text, not JSON.
    const buildConfirmationEnvelope = (subscribeUrl: string): Record<string, any> => ({
        Type: 'SubscriptionConfirmation',
        MessageId: 'sns-msg-1',
        Token: 'token-123',
        TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic',
        Message:
            'You have chosen to subscribe to the topic arn:aws:sns:us-east-1:123456789012:ses-topic.\nTo confirm the subscription, visit the SubscribeURL included in this message.',
        SubscribeURL: subscribeUrl,
        Timestamp: '2025-10-03T12:10:00Z',
        SignatureVersion: '1',
        Signature: 'fake',
        SigningCertURL: 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem',
    })

    it('confirms SubscriptionConfirmation with valid SNS SubscribeURL', async () => {
        const snsEnvelope = buildConfirmationEnvelope(
            'https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&TopicArn=arn:aws:sns:us-east-1:123456789012:ses-topic&Token=token-123'
        )
        const result = await handler.handleWebhook({ body: snsEnvelope, headers: {}, verifySignature: false })
        expect(result.status).toBe(200)
        expect(snsConfirmedSubscriptions).toEqual([
            { topicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic', token: 'token-123' },
        ])
    })

    // Signs like AWS SNS SignatureVersion=1: alphabetical key/value lines of the fields each
    // envelope type signs, with the key whose certificate the fake SNS serves.
    const SIGNED_FIELDS: Record<string, string[]> = {
        Notification: ['Message', 'MessageId', 'Timestamp', 'TopicArn', 'Type'],
        SubscriptionConfirmation: ['Message', 'MessageId', 'SubscribeURL', 'Timestamp', 'Token', 'TopicArn', 'Type'],
    }
    const signEnvelope = (envelope: Record<string, any>): void => {
        const stringToSign = SIGNED_FIELDS[envelope.Type].map((k) => `${k}\n${envelope[k]}`).join('\n') + '\n'
        const sign = createSign('RSA-SHA1')
        sign.update(stringToSign, 'utf8')
        envelope.Signature = sign.sign(snsSigningKeys.privateKey, 'base64')
    }

    it('confirms a signed SubscriptionConfirmation end to end (SubscribeURL is part of the signed string)', async () => {
        const envelope = buildConfirmationEnvelope(
            'https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription&TopicArn=arn:aws:sns:us-east-1:123456789012:ses-topic&Token=token-123'
        )
        signEnvelope(envelope)

        const result = await handler.handleWebhook({ body: envelope, headers: {}, verifySignature: true })
        expect(result.status).toBe(200)
        expect(snsConfirmedSubscriptions).toEqual([
            { topicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic', token: 'token-123' },
        ])
    })

    describe('the SNS signing certificate', () => {
        const certUrl = 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem'
        const signedEnvelope = (signingCertUrl = certUrl): Record<string, any> => {
            const envelope = {
                Type: 'Notification',
                MessageId: 'sns-msg-1',
                TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic',
                Message: 'Successfully validated SNS topic for Amazon SES event publishing.',
                Timestamp: '2025-10-03T12:10:00Z',
                SignatureVersion: '1',
                SigningCertURL: signingCertUrl,
            }
            signEnvelope(envelope)
            return envelope
        }
        const deliverSigned = (signingCertUrl = certUrl): ReturnType<SesWebhookHandler['handleWebhook']> =>
            handler.handleWebhook({ body: signedEnvelope(signingCertUrl), headers: {}, verifySignature: true })

        const otherCertUrls = (count: number): string[] =>
            Array.from(
                { length: count },
                (_, i) =>
                    `https://sns.us-east-1.amazonaws.com/SimpleNotificationService-${i.toString(16).padStart(16, 'f')}.pem`
            )

        const statuses = async (urls: string[]): Promise<number[]> => {
            const results: number[] = []
            for (const url of urls) {
                results.push((await deliverSigned(url)).status)
            }
            return results
        }

        it('is reused for every query or fragment its URL carries while SNS is down', async () => {
            expect(await statuses([certUrl])).toEqual([200])
            snsAvailable = false
            expect(await statuses([`${certUrl}?Version=2`, `${certUrl}#copy`])).toEqual([200, 200])
        })

        it('is no longer reused once more distinct certificates than the cache holds came after it', async () => {
            const urls = otherCertUrls(SNS_SIGNING_CERT_CACHE_SIZE + 1)
            expect(await statuses(urls)).toEqual(urls.map(() => 200))
            snsAvailable = false
            expect(await statuses([urls[0], urls[urls.length - 1]])).toEqual([403, 200])
        })

        it('verifies an envelope whose download was still pending when the cache evicted it', async () => {
            let releaseDownload = (): void => {}
            snsHeldResponses.set(certUrl, new Promise((resolve) => (releaseDownload = resolve)))
            const pending = deliverSigned()

            const others = otherCertUrls(SNS_SIGNING_CERT_CACHE_SIZE)
            expect(await statuses(others)).toEqual(others.map(() => 200))
            releaseDownload()

            expect((await pending).status).toBe(200)
        })

        it.each([
            [
                'an extra leading slash',
                'https://sns.us-east-1.amazonaws.com//SimpleNotificationService-0123456789abcdef.pem',
            ],
            ['a file SNS does not serve', 'https://sns.us-east-1.amazonaws.com/evil.pem'],
            ['a nested path', 'https://sns.us-east-1.amazonaws.com/a/SimpleNotificationService-0123456789abcdef.pem'],
        ])('rejects a correctly signed envelope whose certificate URL has %s', async (_label, url) => {
            expect(await statuses([url])).toEqual([403])
        })

        it('is downloaded again after a failed download', async () => {
            snsAvailable = false
            expect((await deliverSigned()).status).toBe(403)
            snsAvailable = true
            expect((await deliverSigned()).status).toBe(200)
        })

        it('asks SNS to retry a delivery while it cannot be downloaded', async () => {
            snsAvailable = false
            expect(await handler.verifyDelivery(signedEnvelope())).toEqual({
                status: 503,
                body: { error: 'SNS signing certificate unavailable' },
            })
        })
    })

    describe('a Notification whose Message is not JSON', () => {
        const plainText = 'Successfully validated SNS topic for Amazon SES event publishing.'
        const plainTextNotification = (message = plainText): Record<string, any> => ({
            Type: 'Notification',
            MessageId: 'sns-msg-1',
            TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic',
            Message: message,
            Timestamp: '2025-10-03T12:10:00Z',
            SignatureVersion: '1',
            Signature: 'forged',
            SigningCertURL: 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem',
        })
        const ignoredCount = async (): Promise<number> => {
            const metric = await register.getSingleMetric('ses_webhook_ignored_notifications_total')?.get()
            return metric?.values.find((v) => v.labels.reason === 'non_json_message')?.value ?? 0
        }

        it.each([
            { label: 'plain text', message: plainText, logged: plainText },
            { label: 'control character', message: '\u001b[31mforged\nline', logged: ' (31mforged line' },
            {
                label: 'truncated SES JSON',
                message: '{"eventType":"Bounce","mail":{"destination":["victim@example.com"',
                logged: undefined,
            },
        ])(
            'is acknowledged without metrics when signed, logging its $label prefix only if not JSON-shaped',
            async ({ message, logged }) => {
                const warnSpy = jest.spyOn(logger, 'warn')
                const envelope = plainTextNotification(message)
                signEnvelope(envelope)
                const before = await ignoredCount()

                const result = await handler.handleWebhook({ body: envelope, headers: {}, verifySignature: true })

                expect(result.status).toBe(200)
                expect(result.metrics).toEqual([])
                expect(await ignoredCount()).toBe(before + 1)
                expect(warnSpy).toHaveBeenCalledWith(expect.stringContaining('not JSON'), {
                    topicArn: envelope.TopicArn,
                    messageId: envelope.MessageId,
                    messageLength: message.length,
                    messagePrefix: logged,
                })
                warnSpy.mockRestore()
            }
        )

        it('is rejected when its signature does not verify', async () => {
            const before = await ignoredCount()

            const result = await handler.handleWebhook({
                body: plainTextNotification(),
                headers: {},
                verifySignature: true,
            })

            expect(result.status).toBe(403)
            expect(await ignoredCount()).toBe(before)
        })
    })

    it.each([
        ['non-SNS SubscribeURL', 'https://evil.lhr.life/latest/meta-data/iam/security-credentials/role'],
        ['HTTP SubscribeURL', 'http://sns.us-east-1.amazonaws.com/subscribe'],
    ])('rejects SubscriptionConfirmation with %s', async (_label, subscribeUrl) => {
        const result = await handler.handleWebhook({
            body: buildConfirmationEnvelope(subscribeUrl),
            headers: {},
            verifySignature: false,
        })
        expect(result.status).toBe(403)
    })

    it('propagates parentRunId from the tracking code so batch runs get correct attribution', async () => {
        const batchInvocation = {
            functionId: 'workflow-id',
            id: 'child-invocation-id',
            teamId: 1,
            parentRunId: 'batch-run-id',
            state: { actionId: 'email-action' },
        }
        const mailWithParentRun = {
            ...baseMail,
            headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(batchInvocation) }],
            tags: { ph_id: [signer.generateShort(batchInvocation)] },
        }
        const body = [
            {
                eventType: 'Open',
                mail: mailWithParentRun,
                open: { ipAddress: '1.2.3.4', userAgent: 'UA', timestamp: '2025-10-03T12:01:00Z' },
            },
        ]
        const result = await handler.handleWebhook({ body, headers: {} })
        expect(result.status).toBe(200)
        expect(result.metrics).toEqual([
            {
                functionId: 'workflow-id',
                invocationId: 'child-invocation-id',
                actionId: 'email-action',
                parentRunId: 'batch-run-id',
                teamId: '1',
                metricName: 'email_opened',
                properties: { $email_to: 'to@example.com', $email_message_id: 'msg-123' },
                timestamp: '2025-10-03T12:01:00Z',
            },
        ])
    })

    it('parses an SNS envelope Notification event', async () => {
        const snsEnvelope = {
            Type: 'Notification',
            MessageId: 'sns-msg-1',
            TopicArn: 'arn:aws:sns:us-east-1:123456789012:ses-topic',
            Message: JSON.stringify({
                eventType: 'Open',
                mail: baseMail,
                open: {
                    ipAddress: '1.2.3.4',
                    userAgent: 'UA',
                    timestamp: '2025-10-03T12:01:00Z',
                },
            }),
            Timestamp: '2025-10-03T12:10:00Z',
            SignatureVersion: '1',
            Signature: 'fake',
            SigningCertURL: 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem',
        }
        const result = await handler.handleWebhook({ body: snsEnvelope, headers: {}, verifySignature: false })
        expect(result.status).toBe(200)
        expect(result.metrics?.[0].metricName).toBe('email_opened')
    })

    describe('log entries', () => {
        const logCases: { name: string; event: Record<string, any>; level: string; message: string }[] = [
            {
                name: 'Bounce permanent',
                event: {
                    eventType: 'Bounce',
                    mail: baseMail,
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [
                            {
                                emailAddress: 'to@example.com',
                                status: '5.1.1',
                                diagnosticCode: 'mailbox does not exist',
                            },
                        ],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
                level: 'error',
                message: '[Action:act789] Permanent bounce to to@example.com, mailbox does not exist (5.1.1)',
            },
            {
                name: 'Bounce transient',
                event: {
                    eventType: 'Bounce',
                    mail: baseMail,
                    bounce: {
                        bounceType: 'Transient',
                        bouncedRecipients: [
                            { emailAddress: 'to@example.com', status: '4.1.1', diagnosticCode: 'temp' },
                        ],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
                level: 'warn',
                message: '[Action:act789] Transient bounce to to@example.com, temp (4.1.1)',
            },
            {
                name: 'Complaint',
                event: {
                    eventType: 'Complaint',
                    mail: baseMail,
                    complaint: {
                        complainedRecipients: [{ emailAddress: 'to@example.com' }],
                        timestamp: '2025-10-03T12:05:00Z',
                        complaintFeedbackType: 'abuse',
                    },
                },
                level: 'warn',
                message: '[Action:act789] Complaint from to@example.com, feedback type: abuse',
            },
            {
                name: 'RenderingFailure',
                event: {
                    eventType: 'RenderingFailure',
                    mail: baseMail,
                    renderingFailure: { errorMessage: 'bad template', templateName: 'welcome' },
                },
                level: 'error',
                message: '[Action:act789] Rendering failure for template welcome: bad template',
            },
            {
                name: 'Reject',
                event: { eventType: 'Reject', mail: baseMail, reject: { reason: 'spam' } },
                level: 'error',
                message: '[Action:act789] Message rejected by SES: spam',
            },
        ]

        it.each(logCases)('emits a $name log entry', async ({ event, level, message }) => {
            const result = await handler.handleWebhook({ body: [event], headers: {} })
            expect(result.logEntries).toEqual([
                expect.objectContaining({ functionId: 'abc123', invocationId: 'inv456', level, message }),
            ])
        })

        it.each([
            { name: 'Open', event: { eventType: 'Open', mail: baseMail, open: { timestamp: '2025-10-03T12:01:00Z' } } },
            {
                name: 'Delivery',
                event: { eventType: 'Delivery', mail: baseMail, delivery: { timestamp: '2025-10-03T12:03:00Z' } },
            },
            { name: 'Send', event: { eventType: 'Send', mail: baseMail } },
        ])('does not emit a log entry for the info-level $name event', async ({ event }) => {
            const result = await handler.handleWebhook({ body: [event], headers: {} })
            expect(result.logEntries).toEqual([])
        })

        it('emits one log entry per bounced recipient', async () => {
            const body = [
                {
                    eventType: 'Bounce',
                    mail: baseMail,
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [
                            { emailAddress: 'a@example.com', diagnosticCode: 'mailbox full' },
                            { emailAddress: 'b@example.com', diagnosticCode: 'mailbox full' },
                        ],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.logEntries?.map((e) => e.message)).toEqual([
                '[Action:act789] Permanent bounce to a@example.com, mailbox full',
                '[Action:act789] Permanent bounce to b@example.com, mailbox full',
            ])
        })

        it('does not duplicate the status when SES inlines it inside diagnosticCode', async () => {
            const body = [
                {
                    eventType: 'Bounce',
                    mail: baseMail,
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [
                            {
                                emailAddress: 'to@example.com',
                                status: '5.1.1',
                                diagnosticCode: 'smtp; 550 5.1.1 user unknown <to@example.com>',
                            },
                        ],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.logEntries?.[0].message).toBe(
                '[Action:act789] Permanent bounce to to@example.com, smtp; 550 5.1.1 user unknown <to@example.com>'
            )
        })

        it('drops the [Action:...] prefix when the actionId contains unsafe characters', async () => {
            // A ph_id whose actionId would close the Action token early and inject an Actor token
            // must not reach the rich-log viewer with brackets intact.
            const maliciousInvocation = {
                ...baseInvocation,
                state: { actionId: 'act] [Actor:attacker@evil.com' },
            }
            const maliciousMail = {
                ...baseMail,
                headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(maliciousInvocation) }],
                tags: { ph_id: [signer.generateShort(maliciousInvocation)] },
            }
            const body = [
                {
                    eventType: 'Bounce',
                    mail: maliciousMail,
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [{ emailAddress: 'to@example.com', diagnosticCode: 'unknown' }],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.logEntries?.[0].message).toBe('Permanent bounce to to@example.com, unknown')
        })

        it('accepts DeliveryDelay without producing a metric or log (so SNS does not retry)', async () => {
            const body = [
                {
                    eventType: 'DeliveryDelay',
                    mail: baseMail,
                    deliveryDelay: {
                        delayType: 'MailboxFull',
                        timestamp: '2025-10-03T12:06:00Z',
                        delayedRecipients: [{ emailAddress: 'to@example.com' }],
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.status).toBe(200)
            expect(result.metrics).toEqual([])
            expect(result.logEntries).toEqual([])
        })
    })

    describe('email status updates', () => {
        // A transactional send carries the status tag and is addressed To one recipient; the cc copy
        // shares the message, so its feedback must not move the email's status.
        const transactionalMail = {
            ...baseMail,
            destination: ['to@example.com', 'cc@example.com'],
            commonHeaders: { subject: 'Reset your password', to: ['"Jane Doe" <To@Example.com>'] },
            tags: { ...baseMail.tags, ph_email_status: ['true'] },
        }
        const delivery = (recipients: string[]) => ({
            eventType: 'Delivery',
            delivery: { timestamp: '2025-10-03T12:01:00Z', recipients },
        })
        const bounce = (bounceType: string, emailAddress = 'to@example.com') => ({
            eventType: 'Bounce',
            bounce: { bounceType, bouncedRecipients: [{ emailAddress }], timestamp: '2025-10-03T12:02:00Z' },
        })
        const complaint = (emailAddress = 'to@example.com', complaintFeedbackType?: string) => ({
            eventType: 'Complaint',
            complaint: {
                complainedRecipients: [{ emailAddress }],
                timestamp: '2025-10-03T12:03:00Z',
                ...(complaintFeedbackType ? { complaintFeedbackType } : {}),
            },
        })
        const update = (status: string, timestamp: string, reason?: string) => [
            { teamId: '1', invocationId: 'inv456', status, timestamp, ...(reason ? { reason } : {}) },
        ]

        it.each([
            [
                'a delivery to the To recipient',
                {},
                delivery(['to@example.com']),
                update('delivered', '2025-10-03T12:01:00Z'),
            ],
            ['a hard bounce', {}, bounce('Permanent'), update('bounced', '2025-10-03T12:02:00Z', 'hard')],
            [
                'a hard bounce reported with the display name',
                {},
                bounce('Permanent', '"Jane Doe" <To@Example.com>'),
                update('bounced', '2025-10-03T12:02:00Z', 'hard'),
            ],
            ['a soft bounce', {}, bounce('Transient'), update('bounced', '2025-10-03T12:02:00Z', 'soft')],
            [
                'an undetermined bounce',
                {},
                bounce('Undetermined'),
                update('bounced', '2025-10-03T12:02:00Z', 'unknown'),
            ],
            ['a complaint', {}, complaint(), update('complained', '2025-10-03T12:03:00Z')],
            [
                'a complaint reported with the display name',
                {},
                complaint('"Jane Doe" <To@Example.com>'),
                update('complained', '2025-10-03T12:03:00Z'),
            ],
            ['a not-spam correction', {}, complaint('to@example.com', 'Not-Spam'), []],
            [
                'a rejection after SES accepted the send',
                {},
                { eventType: 'Reject', reject: { reason: 'Bad content' } },
                update('failed', transactionalMail.timestamp, 'provider_rejected'),
            ],
            [
                'an open',
                {},
                { eventType: 'Open', open: { timestamp: '2025-10-03T12:04:00Z' } },
                update('opened', '2025-10-03T12:04:00Z'),
            ],
            [
                'a click',
                {},
                { eventType: 'Click', click: { link: 'https://example.com/reset', timestamp: '2025-10-03T12:05:00Z' } },
                update('clicked', '2025-10-03T12:05:00Z'),
            ],
            [
                'an open of an untagged email',
                { tags: baseMail.tags },
                { eventType: 'Open', open: { timestamp: '2025-10-03T12:04:00Z' } },
                [],
            ],
            ['a delivery of an untagged email', { tags: baseMail.tags }, delivery(['to@example.com']), []],
            ['a delivery to the cc recipient only', {}, delivery(['cc@example.com']), []],
            [
                'a delivery to a To recipient whose local part is quoted',
                {
                    destination: ['"Jo" <"\\"jo\\""@example.com>'],
                    commonHeaders: { subject: 'Hi', to: ['"Jo" <"\\"jo\\""@example.com>'] },
                },
                delivery(['"\\"jo\\""@example.com']),
                update('delivered', '2025-10-03T12:01:00Z'),
            ],
            [
                'a delivery to a cc mailbox that differs from To only by quotes',
                {
                    destination: ['jo@example.com', '"\\"jo\\""@example.com'],
                    commonHeaders: { subject: 'Hi', to: ['jo@example.com'] },
                },
                delivery(['"\\"jo\\""@example.com']),
                [],
            ],
            ['a bounce of the cc recipient', {}, bounce('Permanent', 'cc@example.com'), []],
            ['a bounce entry that names two addresses', {}, bounce('Permanent', 'to@example.com, cc@example.com'), []],
            [
                'a named bounce of a cc mailbox that differs from To only by quotes',
                {
                    destination: ['"\\"jo\\""@example.com', '"Jo" <jo@example.com>'],
                    commonHeaders: { subject: 'Hi', to: ['"\\"jo\\""@example.com'] },
                },
                bounce('Permanent', '"Jo" <jo@example.com>'),
                [],
            ],
            ['a complaint from a bcc recipient', {}, complaint('bcc@example.com'), []],
            [
                'a bounce of a test send',
                { headers: [{ name: TRACKING_CODE_HEADER, value: signer.generate(baseInvocation, true) }] },
                bounce('Permanent'),
                [],
            ],
            ['a bounce with only the unsigned tag code', { headers: undefined }, bounce('Permanent'), []],
        ])('gives the status update for %s', async (_desc, mailOverrides, eventFields, expected) => {
            const body = [{ mail: { ...transactionalMail, ...mailOverrides }, ...eventFields }]

            const result = await handler.handleWebhook({ body, headers: {} })

            expect(result.emailStatusUpdates).toEqual(expected)
        })

        it.each([
            ['a transactional email', {}, true],
            ['an email from a workflow step', { tags: baseMail.tags }, undefined],
        ])('marks the event of %s as transactional', async (_desc, mailOverrides, expected) => {
            const body = [{ mail: { ...transactionalMail, ...mailOverrides }, ...delivery(['to@example.com']) }]

            const result = await handler.handleWebhook({ body, headers: {} })

            expect(result.metrics?.[0].properties?.$email_transactional).toEqual(expected)
            expect(result.metrics?.[0].properties?.$email_message_id).toEqual(baseMail.messageId)
        })
    })

    describe('security: TopicArn allowlist + signed-code gate', () => {
        // Two-layer hardening: the TopicArn allowlist restricts which SNS topics we accept events from,
        // and state-changing writes require a signed tracking code (unsigned carriers only contribute
        // to engagement metrics/log entries).
        const buildEnvelope = (
            topicArn: string,
            innerRecord: object,
            envelopeType: 'Notification' | 'SubscriptionConfirmation' = 'Notification'
        ): Record<string, any> => ({
            Type: envelopeType,
            MessageId: 'sns-msg-1',
            TopicArn: topicArn,
            Message:
                envelopeType === 'Notification'
                    ? JSON.stringify(innerRecord)
                    : `You have chosen to subscribe to the topic ${topicArn}.`,
            ...(envelopeType === 'SubscriptionConfirmation'
                ? {
                      Token: 'token-123',
                      SubscribeURL: 'https://sns.us-east-1.amazonaws.com/?Action=ConfirmSubscription',
                  }
                : {}),
            Timestamp: '2025-10-03T12:10:00Z',
            SignatureVersion: '1',
            Signature: 'stubbed',
            SigningCertURL: 'https://sns.us-east-1.amazonaws.com/SimpleNotificationService-0123456789abcdef.pem',
        })

        const globalBounce = {
            eventType: 'Bounce',
            mail: baseMail,
            bounce: {
                bounceType: 'Permanent',
                bounceSubType: 'General',
                bouncedRecipients: [
                    { emailAddress: 'TO@example.com', status: '5.1.1' },
                    { emailAddress: 'someone-else@example.org', status: '5.1.1' },
                ],
                timestamp: '2025-10-03T12:04:00Z',
            },
        }
        const globalDelivery = {
            eventType: 'Delivery',
            mail: baseMail,
            delivery: { timestamp: '2025-10-03T12:05:00Z', recipients: ['to@example.com'] },
        }

        it.each([
            ['an allowlisted topic', ['arn:aws:sns:us-east-1:123456789012:allowed-topic'], true, ['TO@example.com']],
            ['an empty allowlist', [], true, undefined],
            ['a raw delivery', ['arn:aws:sns:us-east-1:123456789012:allowed-topic'], false, undefined],
        ] as const)(
            'writes the global hard-bounce list only for sent-to addresses from %s',
            async (_label, topics, enveloped, expected) => {
                const restricted = new SesWebhookHandler(signer, [...topics])
                const wrap = (record: object): object =>
                    enveloped ? buildEnvelope('arn:aws:sns:us-east-1:123456789012:allowed-topic', record) : [record]
                const bounce = await restricted.handleWebhook({
                    body: wrap(globalBounce),
                    headers: {},
                    verifySignature: false,
                })
                const delivery = await restricted.handleWebhook({
                    body: wrap(globalDelivery),
                    headers: {},
                    verifySignature: false,
                })
                expect(bounce.hardBounceRecipients?.[0].nonexistentAddresses).toEqual(expected)
                expect(delivery.deliveredRecipients?.[0].clearsGlobalHardBounces).toEqual(expected ? true : undefined)
            }
        )

        it.each([
            [
                'a named recipient',
                '"Recipient Name" <to@example.com>',
                '"Recipient Name" <TO@example.com>',
                ['TO@example.com'],
            ],
            [
                'a mailbox hidden in a quoted local part',
                '"Hidden" <"x<victim@example.net>"@example.org>',
                '"Hidden" <"x<victim@example.net>"@example.org>',
                undefined,
            ],
            [
                'a bare report of a mailbox hidden in the sent-to entry',
                '"Hidden" <"x<victim@example.net>"@example.org>',
                'victim@example.net',
                undefined,
            ],
        ])(
            'writes the global hard-bounce list for %s only when the report names the sent-to mailbox',
            async (_label, destination, reported, expected) => {
                const restricted = new SesWebhookHandler(signer, ['arn:aws:sns:us-east-1:123456789012:allowed-topic'])
                const record = {
                    ...globalBounce,
                    mail: { ...baseMail, destination: [destination] },
                    bounce: {
                        ...globalBounce.bounce,
                        bouncedRecipients: [{ emailAddress: reported, status: '5.1.1' }],
                    },
                }

                const result = await restricted.handleWebhook({
                    body: buildEnvelope('arn:aws:sns:us-east-1:123456789012:allowed-topic', record),
                    headers: {},
                    verifySignature: false,
                })

                expect(result.hardBounceRecipients?.[0]?.nonexistentAddresses).toEqual(expected)
                expect(result.hardBounceRecipients?.[0]?.emailAddresses).toEqual(expected)
            }
        )

        it('rejects a Notification whose TopicArn is not on the allowlist before checking its signature', async () => {
            const restricted = new SesWebhookHandler(signer, ['arn:aws:sns:us-east-1:123456789012:allowed-topic'])
            const envelope = buildEnvelope('arn:aws:sns:us-east-1:999999999999:other-topic', {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress: 'recipient@example.com', diagnosticCode: 'bad' }],
                    timestamp: '2025-10-03T12:04:00Z',
                },
            })
            const result = await restricted.handleWebhook({ body: envelope, headers: {}, verifySignature: true })
            expect(result).toEqual({ status: 403, body: { error: 'SNS TopicArn not allowed' } })
        })

        it('accepts a Notification whose TopicArn matches the allowlist', async () => {
            const restricted = new SesWebhookHandler(signer, ['arn:aws:sns:us-east-1:123456789012:allowed-topic'])
            const envelope = buildEnvelope('arn:aws:sns:us-east-1:123456789012:allowed-topic', {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress: 'to@example.com', diagnosticCode: 'bad' }],
                    timestamp: '2025-10-03T12:04:00Z',
                },
            })
            const result = await restricted.handleWebhook({ body: envelope, headers: {}, verifySignature: false })
            expect(result.status).toBe(200)
            expect(result.hardBounceRecipients).toEqual([
                { teamId: '1', emailAddresses: ['to@example.com'], diagnostic: 'bad' },
            ])
        })

        it('empty allowlist means no restriction (dev/test backward compat)', async () => {
            // The default `handler` in the outer beforeEach was constructed without an allowlist.
            const envelope = buildEnvelope('arn:aws:sns:us-east-1:999999999999:some-topic', {
                eventType: 'Bounce',
                mail: baseMail,
                bounce: {
                    bounceType: 'Permanent',
                    bouncedRecipients: [{ emailAddress: 'to@example.com', diagnosticCode: 'bad' }],
                    timestamp: '2025-10-03T12:04:00Z',
                },
            })
            const result = await handler.handleWebhook({ body: envelope, headers: {}, verifySignature: false })
            expect(result.status).toBe(200)
        })

        it('rejects a SubscriptionConfirmation from a disallowed topic', async () => {
            const restricted = new SesWebhookHandler(signer, ['arn:aws:sns:us-east-1:123456789012:allowed-topic'])
            const envelope = buildEnvelope(
                'arn:aws:sns:us-east-1:999999999999:other-topic',
                {},
                'SubscriptionConfirmation'
            )
            const result = await restricted.handleWebhook({ body: envelope, headers: {}, verifySignature: false })
            expect(result.status).toBe(403)
        })

        it('does not populate suppression writes for an unsigned tracking code', async () => {
            // Only signed tracking codes drive state changes. Unsigned codes still contribute to
            // metrics/log entries (engagement signal) but not to suppression / opt-out / delivery resets.
            const unsignedMail = {
                ...baseMail,
                headers: undefined,
                tags: { ph_id: [signer.generateShort(baseInvocation)] },
            }
            const body = [
                {
                    eventType: 'Bounce',
                    mail: unsignedMail,
                    bounce: {
                        bounceType: 'Transient',
                        bouncedRecipients: [{ emailAddress: 'soft-bounce@example.com', diagnosticCode: 'temp' }],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
                {
                    eventType: 'Bounce',
                    mail: unsignedMail,
                    bounce: {
                        bounceType: 'Permanent',
                        bouncedRecipients: [{ emailAddress: 'hard-bounce@example.com', diagnosticCode: 'bad' }],
                        timestamp: '2025-10-03T12:04:00Z',
                    },
                },
                {
                    eventType: 'Delivery',
                    mail: unsignedMail,
                    delivery: { timestamp: '2025-10-03T12:05:00Z', recipients: ['delivered@example.com'] },
                },
                {
                    eventType: 'Complaint',
                    mail: unsignedMail,
                    complaint: {
                        complainedRecipients: [{ emailAddress: 'complainer@example.com' }],
                        timestamp: '2025-10-03T12:06:00Z',
                    },
                },
            ]
            const result = await handler.handleWebhook({ body, headers: {} })
            expect(result.status).toBe(200)
            expect(result.transientBounceRecipients).toEqual([])
            expect(result.hardBounceRecipients).toEqual([])
            expect(result.complainedRecipients).toEqual([])
            expect(result.deliveredRecipients).toEqual([])
            // Metrics are unaffected — engagement signal is still emitted for the parsed events.
            expect(result.metrics?.length).toBeGreaterThan(0)
        })
    })
    describe('nonexistentRecipients', () => {
        // A sender-side rejection going global would let one team's broken DNS block valid addresses for all.
        it.each([
            ['Permanent', 'NoEmail', undefined, undefined, true],
            ['Permanent', 'General', '5.1.1', 'smtp; 550 5.1.1 user unknown', true],
            ['Permanent', 'General', '5.1.10', 'smtp; 556 5.1.10 null MX', true],
            ['Permanent', 'General', undefined, 'smtp; 550 5.1.1 user unknown', true],
            ['Permanent', 'General', '5.7.1', 'smtp; 550 5.7.1 rejected by DMARC policy', false],
            ['Permanent', 'General', '5.7.26', 'smtp; 550 5.7.26 rejected for 5.1.1.example.com', false],
            ['Permanent', 'General', undefined, 'smtp; 550 5.7.26 rejected for 5.1.1.example.com', false],
            ['Permanent', 'General', undefined, 'smtp; 554 sender domain blocked', false],
            ['Permanent', 'Suppressed', '5.1.1', undefined, false],
            ['Permanent', 'OnAccountSuppressionList', undefined, undefined, false],
            ['Transient', 'General', '5.1.1', 'smtp; 550 5.1.1 user unknown', false],
        ] as const)(
            '%s/%s bounce with status %s counts: %s',
            (bounceType, bounceSubType, status, diagnosticCode, expected) => {
                const recipients = nonexistentRecipients({
                    bounceType,
                    bounceSubType,
                    bouncedRecipients: [{ emailAddress: 'to@example.com', status, diagnosticCode }],
                    timestamp: '2026-01-01T00:00:00.000Z',
                })
                expect(recipients).toEqual(expected ? ['to@example.com'] : [])
            }
        )
    })
})
