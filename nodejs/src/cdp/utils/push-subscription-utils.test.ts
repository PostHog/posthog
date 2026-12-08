import { createHash } from 'crypto'

import { EncryptedFields } from './encryption-utils'
import {
    DeviceBinding,
    MAX_DEVICE_TOKENS_PER_APP,
    deviceBindingKey,
    deviceSubscriptionKey,
    encodeDeviceBinding,
    getDevicePushSubscriptionToken,
    getDevicePushSubscriptions,
    getVerifiedDevicePushSubscriptions,
} from './push-subscription-utils'

describe('getDevicePushSubscriptionToken', () => {
    const encryptedFields = new EncryptedFields('01234567890123456789012345678901')

    it('returns null when person properties are undefined', () => {
        expect(getDevicePushSubscriptionToken(undefined, 'my-project', encryptedFields)).toBeNull()
    })

    it('returns null when the property is missing', () => {
        expect(getDevicePushSubscriptionToken({}, 'my-project', encryptedFields)).toBeNull()
    })

    it('returns null when the property value is not a string', () => {
        expect(
            getDevicePushSubscriptionToken({ $device_push_subscription_my_project: 123 }, 'my_project', encryptedFields)
        ).toBeNull()
    })

    it('decrypts and returns the token for the matching app identifier', () => {
        const token = 'device-token-abc123'
        const encrypted = encryptedFields.encrypt(token)
        const properties = {
            [`$device_push_subscription_my-project`]: encrypted,
        }

        expect(getDevicePushSubscriptionToken(properties, 'my-project', encryptedFields)).toBe(token)
    })

    it('returns null for a non-matching app identifier', () => {
        const encrypted = encryptedFields.encrypt('device-token-abc123')
        const properties = {
            $device_push_subscription_other_project: encrypted,
        }

        expect(getDevicePushSubscriptionToken(properties, 'my-project', encryptedFields)).toBeNull()
    })

    it('returns null when the stored value fails to decrypt (a forged plaintext token is rejected)', () => {
        const properties = {
            [`$device_push_subscription_my-project`]: 'not-encrypted-value',
        }

        expect(getDevicePushSubscriptionToken(properties, 'my-project', encryptedFields)).toBeNull()
    })
})

describe('getDevicePushSubscriptions', () => {
    const encryptedFields = new EncryptedFields('01234567890123456789012345678901')
    const store = (appId: string, ...tokens: string[]): Record<string, string> =>
        Object.fromEntries(tokens.map((t) => [deviceSubscriptionKey(appId, t), encryptedFields.encrypt(t)]))

    it('returns every device registered for the app', () => {
        // The bug this fixes: a second device on the same app used to replace the first.
        const properties = store('my-project', 'token-phone', 'token-tablet')

        const tokens = getDevicePushSubscriptions(properties, 'my-project', encryptedFields).map((s) => s.token)

        expect(tokens.sort()).toEqual(['token-phone', 'token-tablet'])
    })

    it('still reads a device stored under the pre-per-device key', () => {
        // Devices registered before this change keep that key until they register again.
        const properties = {
            '$device_push_subscription_my-project': encryptedFields.encrypt('legacy-token'),
            ...store('my-project', 'new-token'),
        }

        const tokens = getDevicePushSubscriptions(properties, 'my-project', encryptedFields).map((s) => s.token)

        expect(tokens.sort()).toEqual(['legacy-token', 'new-token'])
    })

    it('sends once to a device holding the same token under both key shapes', () => {
        const token = 'same-token'
        const properties = {
            '$device_push_subscription_my-project': encryptedFields.encrypt(token),
            ...store('my-project', token),
        }

        expect(getDevicePushSubscriptions(properties, 'my-project', encryptedFields)).toHaveLength(1)
    })

    it('reports the key each token came from so one dead device can be pruned alone', () => {
        const properties = store('my-project', 'token-phone')

        const [subscription] = getDevicePushSubscriptions(properties, 'my-project', encryptedFields)

        expect(subscription.propertyKeys).toEqual([deviceSubscriptionKey('my-project', 'token-phone')])
    })

    it('carries every key holding one token, so pruning removes them together', () => {
        // A device stored under both shapes: removing only one leaves the other to fail on the next
        // send and be pruned then, so the person keeps a dead token for an extra notification.
        const token = 'token-phone'
        const properties = {
            '$device_push_subscription_my-project': encryptedFields.encrypt(token),
            [deviceSubscriptionKey('my-project', token)]: encryptedFields.encrypt(token),
        }

        const subscriptions = getDevicePushSubscriptions(properties, 'my-project', encryptedFields)

        expect(subscriptions).toHaveLength(1)
        expect(subscriptions[0].propertyKeys).toEqual([
            '$device_push_subscription_my-project',
            deviceSubscriptionKey('my-project', token),
        ])
    })

    it('ignores another app, including one whose name extends this one', () => {
        const properties = {
            ...store('my-project', 'mine'),
            ...store('my-project-staging', 'theirs'),
        }

        const tokens = getDevicePushSubscriptions(properties, 'my-project', encryptedFields).map((s) => s.token)

        expect(tokens).toEqual(['mine'])
    })

    it('skips a value that fails to decrypt but keeps the rest', () => {
        const properties = {
            ...store('my-project', 'good-token'),
            '$device_push_subscription_my-project:forged': 'not-encrypted-value',
        }

        const tokens = getDevicePushSubscriptions(properties, 'my-project', encryptedFields).map((s) => s.token)

        expect(tokens).toEqual(['good-token'])
    })

    it('caps how many devices one person and app can fan out to', () => {
        const tokens = Array.from({ length: MAX_DEVICE_TOKENS_PER_APP + 5 }, (_, i) => `token-${i}`)

        expect(getDevicePushSubscriptions(store('my-project', ...tokens), 'my-project', encryptedFields)).toHaveLength(
            MAX_DEVICE_TOKENS_PER_APP
        )
    })

    it('derives the same key the registration endpoint writes', () => {
        // Both sides hash the raw token; if they drift, a registration lands on a key sends never read.
        expect(deviceSubscriptionKey('my-project', 'device-token-abc123')).toBe(
            '$device_push_subscription_my-project:7d8d408df65cffa5'
        )
    })
})

describe('getVerifiedDevicePushSubscriptions', () => {
    const encryptedFields = new EncryptedFields('01234567890123456789012345678901')
    const recipient = { teamId: 7, appIdentifier: 'my-project', distinctId: 'user-1' }
    const bindingKeys = 'local-dev-workflows-transactional-push-jwt'
    const device = (token: string, binding: Partial<DeviceBinding> | null = {}): Record<string, string> => ({
        [deviceSubscriptionKey('my-project', token)]: encryptedFields.encrypt(token),
        ...(binding
            ? {
                  [deviceBindingKey('my-project', token)]: encodeDeviceBinding(
                      { ...recipient, token, ...binding },
                      bindingKeys
                  )!,
              }
            : {}),
    })
    const verifiedTokens = (properties: Record<string, any>, keys = bindingKeys): string[] =>
        getVerifiedDevicePushSubscriptions(properties, recipient, encryptedFields, keys).map((s) => s.token)

    it('returns a device bound to this project, app and distinct id', () => {
        expect(verifiedTokens(device('good-token'))).toEqual(['good-token'])
    })

    it.each([
        ['an unverified registration', null],
        ['a binding copied from another project', { teamId: 8 }],
        ['a binding for another app', { appIdentifier: 'other-project' }],
        ['a binding that arrived through a profile merge', { distinctId: 'attacker' }],
        ['a binding made for a different token', { token: 'other-token' }],
    ])('skips %s', (_name, binding) => {
        expect(verifiedTokens({ ...device('good-token'), ...device('bad-token', binding) })).toEqual(['good-token'])
    })

    it('decrypts only the devices that carry a binding', () => {
        const unbound = Object.assign({}, ...Array.from({ length: 50 }, (_, i) => device(`public-${i}`, null)))
        const decrypt = jest.spyOn(encryptedFields, 'decrypt')

        expect(verifiedTokens({ ...unbound, ...device('good-token') })).toEqual(['good-token'])
        expect(decrypt).toHaveBeenCalledTimes(1)
        decrypt.mockRestore()
    })

    const bindingJson = JSON.stringify({
        v: 1,
        team_id: 7,
        app_id: 'my-project',
        distinct_id: 'user-1',
        token_sha256: createHash('sha256').update('a-bad-token').digest('hex'),
    })
    it.each([
        ['set as plain text', bindingJson],
        // Anyone can have a device token encrypted by registering it, so that key must not make a binding.
        ['encrypted with the device token key', encryptedFields.encrypt(bindingJson)],
        ['of the right length with a multibyte character', `v1.${'a'.repeat(63)}é`],
        ['that is not a string', 42],
    ])('skips a binding %s', (_name, forged) => {
        const properties = {
            ...device('a-bad-token', null),
            [deviceBindingKey('my-project', 'a-bad-token')]: forged,
            ...device('good-token'),
        }

        expect(verifiedTokens(properties)).toEqual(['good-token'])
    })

    it.each([
        // Django's importer tests check the same values, so the two stay in step.
        ['user-1', 'v1.4e420367e60507a341a7be189844d5de503e9d3f741c651164d58536048db9f9'],
        ['usér-🚀', 'v1.2c32f21be0ff66026c73206e0ddb065c39592d92ca67b81e86cec8a400f2e88b'],
    ])('signs a binding for %s the same way as Django', (distinctId, expected) => {
        expect(
            encodeDeviceBinding({ teamId: 7, appIdentifier: 'my-app', distinctId, token: 'a1b2c3d4' }, bindingKeys)
        ).toEqual(expected)
    })

    it.each([
        ['accepts a binding signed with an older key', `new-key,${bindingKeys}`, ['good-token']],
        ['rejects a binding signed with a removed key', 'new-key', []],
        ['verifies nothing when no key is configured', '', []],
    ])('%s', (_name, keys, expected) => {
        expect(verifiedTokens(device('good-token'), keys)).toEqual(expected)
    })

    it('makes no binding when no key is configured', () => {
        expect(encodeDeviceBinding({ ...recipient, token: 'good-token' }, ' , ')).toBeUndefined()
    })

    it('skips a device token copied under another device key', () => {
        const properties = device('good-token')
        properties[deviceSubscriptionKey('my-project', 'other-token')] =
            properties[deviceSubscriptionKey('my-project', 'good-token')]

        expect(verifiedTokens(properties)).toEqual(['good-token'])
    })

    it('never reads the app-wide key, which has no binding', () => {
        expect(verifiedTokens({ '$device_push_subscription_my-project': encryptedFields.encrypt('legacy') })).toEqual(
            []
        )
    })

    it('does not let unverified devices crowd a verified one out of the cap', () => {
        const unverified = Array.from({ length: MAX_DEVICE_TOKENS_PER_APP + 5 }, (_, i) => device(`a-${i}`, null))

        expect(verifiedTokens(Object.assign({}, ...unverified, device('zz-verified')))).toEqual(['zz-verified'])
    })

    it('leaves the reader workflows use unchanged', () => {
        const properties = { ...device('good-token'), ...device('unverified', null) }

        expect(
            getDevicePushSubscriptions(properties, 'my-project', encryptedFields)
                .map((s) => s.token)
                .sort()
        ).toEqual(['good-token', 'unverified'])
    })
})
