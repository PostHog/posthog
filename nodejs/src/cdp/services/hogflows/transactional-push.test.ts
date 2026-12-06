import { isTokenForBody, isTokenForPerson, transactionalPushMacs } from './transactional-push'

const BODY = '{"distinct_id": "ada", "variables": {}}'

describe('transactional push token macs', () => {
    it.each([
        ['body', BODY, '1f97f1302ce3e854cde2f9b495dc7d583497ae0c481518cd99c1f9330180b3d3'],
        ['person', 'ada', '20b4a609cb84676b25e0229b5e39b5582c0bc36655d92c6c7641f73ac4316ed9'],
    ] as const)('matches the %s mac Django signs', (purpose, value, expected) => {
        // The same vectors are pinned in products/messaging/backend/tests/api/test_transactional_push.py.
        expect(transactionalPushMacs('test-push-key', purpose, value)).toEqual([expected])
    })

    it.each([
        ['signed with the newest key', 'new-key', true],
        ['signed with a key from before the rotation', 'old-key', true],
        ['signed with a key that was rotated out', 'gone-key', false],
    ])('accepts a body %s only while that key is configured', (_name, signingKey, accepted) => {
        const [mac] = transactionalPushMacs(signingKey, 'body', BODY)

        expect(isTokenForBody({ body_mac: mac }, BODY, 'new-key, old-key')).toBe(accepted)
    })

    it.each([
        ['another body', () => isTokenForBody({ body_mac: transactionalPushMacs('k', 'body', '{}')[0] }, BODY, 'k')],
        [
            'another person',
            () => isTokenForPerson({ person_mac: transactionalPushMacs('k', 'person', 'bo')[0] }, 'ada', 'k'),
        ],
        [
            'a person mac used as the body mac',
            () => isTokenForBody({ body_mac: transactionalPushMacs('k', 'person', BODY)[0] }, BODY, 'k'),
        ],
    ])('refuses the mac of %s', (_name, check) => {
        expect(check()).toBe(false)
    })
})
