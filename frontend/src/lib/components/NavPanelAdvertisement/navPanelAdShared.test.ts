import { BroadcastPayload, isBroadcastPayload } from './navPanelAdShared'

const VALID_PAYLOAD: BroadcastPayload = {
    broadcast: 'managed-warehouse-beta',
    text: 'Query everything in one place.',
    title: 'Managed warehouse beta',
}

const CTA = { text: 'Try it', href: '/data-warehouse' }

describe('navPanelAdShared', () => {
    describe('isBroadcastPayload', () => {
        // Broadcast payloads are hand-authored in the feature flag, so the guard has to keep
        // accepting a payload that names no product.
        it.each([
            ['without productKey', VALID_PAYLOAD, true],
            ['with a productKey', { ...VALID_PAYLOAD, productKey: 'session_replay' }, true],
            ['with an explicitly undefined productKey', { ...VALID_PAYLOAD, productKey: undefined }, true],
            ['with a non-string productKey', { ...VALID_PAYLOAD, productKey: 42 }, false],
            ['with a requiredFlag', { ...VALID_PAYLOAD, requiredFlag: 'phai-sandbox-mode' }, true],
            ['with an empty requiredFlag', { ...VALID_PAYLOAD, requiredFlag: ' ' }, false],
            ['missing a required field', { ...VALID_PAYLOAD, title: undefined }, false],
            ['not an object', 'managed-warehouse-beta', false],
            ['still carrying the old emoji fields', { ...VALID_PAYLOAD, emoji: '🏠', emojiLabel: 'house' }, true],
            ['with html and no text', { ...VALID_PAYLOAD, text: undefined, html: '<p>Hi</p>' }, true],
            ['with neither text nor html', { ...VALID_PAYLOAD, text: '' }, false],
            [
                'with an in-app and an https CTA',
                { ...VALID_PAYLOAD, ctas: [CTA, { ...CTA, href: 'https://posthog.com' }] },
                true,
            ],
            ['with a mailto CTA', { ...VALID_PAYLOAD, ctas: [{ ...CTA, href: 'mailto:hey@example.com' }] }, true],
            ['with more CTAs than fit', { ...VALID_PAYLOAD, ctas: [CTA, CTA, CTA] }, false],
            ['with a CTA missing its label', { ...VALID_PAYLOAD, ctas: [{ ...CTA, text: ' ' }] }, false],
            ['with a javascript CTA', { ...VALID_PAYLOAD, ctas: [{ ...CTA, href: 'javascript:alert(1)' }] }, false],
            ['with a protocol-relative CTA', { ...VALID_PAYLOAD, ctas: [{ ...CTA, href: '//example.com' }] }, false],
            [
                'with a backslash protocol-relative CTA',
                { ...VALID_PAYLOAD, ctas: [{ ...CTA, href: '/\\example.com' }] },
                false,
            ],
            ['with an http CTA', { ...VALID_PAYLOAD, ctas: [{ ...CTA, href: 'http://example.com' }] }, false],
            ['with ctas that are not a list', { ...VALID_PAYLOAD, ctas: CTA }, false],
        ])('accepts or rejects a payload %s', (_description, value, expected) => {
            expect(isBroadcastPayload(value)).toBe(expected)
        })
    })
})
