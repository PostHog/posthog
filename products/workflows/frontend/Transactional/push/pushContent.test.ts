import { webcrypto } from 'crypto'

import type { MessageTemplateApi } from 'products/messaging/frontend/generated/api.schemas'

import {
    EMPTY_PUSH_DRAFT,
    pushContentFrom,
    pushDataError,
    pushDigest,
    pushDraftError,
    pushDraftFrom,
    variablesInPush,
} from './pushContent'

describe('pushContent', () => {
    it('reads back what it saves, so a saved push shows no unsaved changes', () => {
        const draft = {
            title: 'Order {{ variables.order_id }}',
            body: 'Shipped',
            image: '',
            link: 'myapp://orders',
            data: '{\n  "order_id": "{{ variables.order_id }}"\n}',
            channels: [3, 7],
        }

        expect(pushDraftFrom(pushContentFrom(draft))).toEqual(draft)
    })

    it.each([
        ['empty data', '', null],
        ['an object of strings', '{"a": "1"}', null],
        ['invalid JSON', '{"a": ', 'Enter valid JSON, like {"order_id": "{{ variables.order_id }}"}.'],
        ['a list', '["a"]', 'Enter a JSON object of keys and values.'],
        ['a number value', '{"a": 1}', 'Each value must be a string, because Firebase only delivers string values.'],
    ])('checks %s', (_name, data, expected) => {
        expect(pushDataError(data)).toEqual(expected)
    })

    it.each([
        ['ten apps', [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], null],
        ['eleven apps', [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], 'Choose at most 10 apps to send through'],
    ])('checks a push sent through %s', (_name, channels, expected) => {
        expect(pushDraftError({ ...EMPTY_PUSH_DRAFT, title: 'Hi', body: 'There', channels })).toEqual(expected)
    })

    it('lists the variables a push reads anywhere, once each, in order', () => {
        expect(
            variablesInPush({
                ...EMPTY_PUSH_DRAFT,
                title: 'Hi {{ variables.first_name }}',
                body: '{% if variables.vip %}VIP{% endif %} {{ variables.first_name }}',
                image: "https://example.com/{{ variables['avatar id'] }}.png",
                link: 'myapp://orders/{{ variables[ "order_id" ] }}',
                data: '{"ref": "{{ variables.ref | default: variables.fallback }}"}',
            })
        ).toEqual(['first_name', 'vip', 'avatar id', 'order_id', 'ref', 'fallback'])
    })

    it.each([
        ['many openings that never close', `{{ variables.code }} ${'{{ x '.repeat(40_000)}`],
        ['many tags and no later expression', `{{ variables.code }} ${'{% x %}'.repeat(40_000)}`],
        ['many expressions and no tag after the first', `{{ variables.code }} ${'{{ x }}'.repeat(40_000)}`],
    ])('finds the variables in a push with %s, without rescanning the text', (_name, body) => {
        const started = performance.now()

        const variables = variablesInPush({ ...EMPTY_PUSH_DRAFT, title: '{% if variables.vip %}{% endif %}', body })

        expect(variables).toEqual(['vip', 'code'])
        expect(performance.now() - started).toBeLessThan(500)
    })

    it('computes the digest the API compares when a push is made sendable', async () => {
        // The same template and hash are in products/messaging/backend/tests/api/test_transactional_push.py.
        const template = {
            id: '0190f1d2-3c4b-7a5e-9f00-112233445566',
            name: 'Zoë "q" \\ \u2028 😀',
            type: 'push',
            sensitive: true,
            content: {
                push: {
                    title: 'a\n\t\u0001\u007f',
                    body: 'b',
                    data: { '\uff5e': 'x', '😀': 'y', a: '', B: '1' },
                    channels: [13, 2],
                },
            },
        } as unknown as MessageTemplateApi

        // jsdom has no SubtleCrypto, which every browser the app supports does.
        const original = globalThis.crypto
        Object.defineProperty(globalThis, 'crypto', { value: webcrypto, configurable: true })
        try {
            expect(await pushDigest(template)).toEqual(
                '6c63aea3fe3b7ee9216ca71246fa54610aa7b7b110242ecb8d9d96271528cd26'
            )
        } finally {
            Object.defineProperty(globalThis, 'crypto', { value: original, configurable: true })
        }
    })
})
