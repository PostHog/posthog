import { isTokenForBody, transactionalPushBodyMacs } from './transactional-push'

const BODY = '{"distinct_id": "ada", "variables": {}}'

describe('transactional push body mac', () => {
    it('matches the mac Django signs', () => {
        // The same vector is pinned in products/messaging/backend/tests/api/test_transactional_push.py.
        expect(transactionalPushBodyMacs('test-push-key', BODY)).toEqual([
            '1f97f1302ce3e854cde2f9b495dc7d583497ae0c481518cd99c1f9330180b3d3',
        ])
    })

    it.each([
        ['signed with the newest key', 'new-key', true],
        ['signed with a key from before the rotation', 'old-key', true],
        ['signed with a key that was rotated out', 'gone-key', false],
    ])('accepts a body %s only while that key is configured', (_name, signingKey, accepted) => {
        const [mac] = transactionalPushBodyMacs(signingKey, BODY)

        expect(isTokenForBody({ body_mac: mac }, BODY, 'new-key, old-key')).toBe(accepted)
    })

    it('refuses the mac of another body', () => {
        const [mac] = transactionalPushBodyMacs('new-key', '{"distinct_id": "ada", "variables": {"code": "1"}}')

        expect(isTokenForBody({ body_mac: mac }, BODY, 'new-key')).toBe(false)
    })
})
