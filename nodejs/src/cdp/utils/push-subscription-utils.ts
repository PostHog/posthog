import { createHash, createHmac, timingSafeEqual } from 'crypto'

import { template as nativePushTemplate } from '../templates/_destinations/push/push.template'
import type { HogFunctionInvocationGlobals } from '../types'
import { EncryptedFields } from './encryption-utils'
import { parseJwtKeys } from './jwt-utils'

export const NATIVE_PUSH_TEMPLATE_ID = nativePushTemplate.id

export const DEVICE_SUBSCRIPTION_PREFIX = '$device_push_subscription_'

export const DEVICE_BINDING_PREFIX = '$device_push_binding_'

const DEVICE_BINDING_VERSION = 1

// Mirrors DEVICE_BINDING_MAC_PURPOSE in posthog/api/integration_push_tokens.py.
const DEVICE_BINDING_MAC_PURPOSE = 'posthog:workflows:push_device_binding'

const DEVICE_BINDING_PATTERN = new RegExp(`^v${DEVICE_BINDING_VERSION}\\.[0-9a-f]{64}$`)

/** Upper bound on devices addressed for one person and app in a single send. */
export const MAX_DEVICE_TOKENS_PER_APP = 20

export interface DeviceSubscription {
    /** Every person property holding this token, so a dead token is pruned from all of them at once.
     * A device can appear under both supported key shapes, and removing one would leave the other to
     * fail on the next send. */
    propertyKeys: string[]
    token: string
}

// Shared by delivery, the opt-out check and the frequency cap, so all three act on the same person.
export function pushRecipientOtherThanRunPerson(
    distinctIdInput: unknown,
    globals: Pick<HogFunctionInvocationGlobals, 'event' | 'person'>
): string | null {
    const input = typeof distinctIdInput === 'string' ? distinctIdInput : ''
    // Capture keeps surrounding whitespace in a distinct id, so the run's own id must match exactly first.
    const runDistinctId = runDistinctIdMatching(input, globals)
    if (runDistinctId !== undefined) {
        return null
    }
    const distinctId = input.trim()
    // An empty input (a batch run's event has no distinct_id) keeps the run's person.
    return distinctId || null
}

export function runDistinctIdMatching(
    input: string,
    globals: Pick<HogFunctionInvocationGlobals, 'event' | 'person'>
): string | undefined {
    const runDistinctIds = [globals.event?.distinct_id, globals.person?.distinct_id].filter(
        (id): id is string => typeof id === 'string' && id !== ''
    )
    return runDistinctIds.find((id) => id === input) ?? runDistinctIds.find((id) => id === input.trim())
}

function tokenDigest(token: string): string {
    return createHash('sha256').update(token).digest('hex')
}

/** Person property key holding one device's push token. */
export function deviceSubscriptionKey(appIdentifier: string, token: string): string {
    return `${DEVICE_SUBSCRIPTION_PREFIX}${appIdentifier}:${tokenDigest(token).slice(0, 16)}`
}

/** Person property key holding the proof that one device was registered by its verified owner. */
export function deviceBindingKey(appIdentifier: string, token: string): string {
    return `${DEVICE_BINDING_PREFIX}${appIdentifier}:${tokenDigest(token).slice(0, 16)}`
}

export interface DeviceBinding {
    teamId: number
    appIdentifier: string
    distinctId: string
    token: string
}

function deviceBindingMacs(binding: DeviceBinding, commaSeparatedKeys: string): string[] {
    const fields = JSON.stringify([
        binding.teamId,
        binding.appIdentifier,
        binding.distinctId,
        tokenDigest(binding.token),
    ])
    return parseJwtKeys(commaSeparatedKeys).map((key) => {
        const purposeKey = createHmac('sha256', key).update(DEVICE_BINDING_MAC_PURPOSE).digest()
        return `v${DEVICE_BINDING_VERSION}.${createHmac('sha256', purposeKey).update(fields).digest('hex')}`
    })
}

/**
 * Signed with a key only PostHog holds, so a plain `$set` can copy a binding but cannot make one. The project, app
 * and distinct ID it signs stop a copied binding from working anywhere else, including on a profile it reached
 * through a merge. Returns undefined when no key is configured, so the device is never verified.
 */
export function encodeDeviceBinding(binding: DeviceBinding, commaSeparatedKeys: string): string | undefined {
    return deviceBindingMacs(binding, commaSeparatedKeys)[0]
}

function bindingMatches(value: unknown, expected: DeviceBinding, commaSeparatedKeys: string): boolean {
    // Also keeps a multibyte value of the right length out of timingSafeEqual, which throws on a byte-length mismatch.
    if (typeof value !== 'string' || !DEVICE_BINDING_PATTERN.test(value)) {
        return false
    }
    // Every key, so a binding written before a key rotation still counts.
    return deviceBindingMacs(expected, commaSeparatedKeys).some(
        (mac) => mac.length === value.length && timingSafeEqual(Buffer.from(mac), Buffer.from(value))
    )
}

/**
 * The devices that were registered for this exact distinct ID in this project and app by their verified
 * owner. A transactional push can carry a sign-in code, so it reaches only these, never a device that a
 * public registration, a profile merge or a copied property put on the person.
 */
export function getVerifiedDevicePushSubscriptions(
    personProperties: Record<string, any> | undefined,
    recipient: { teamId: number; appIdentifier: string; distinctId: string },
    encryptedFields: EncryptedFields,
    bindingKeys: string
): DeviceSubscription[] {
    if (!personProperties) {
        return []
    }
    const devicePrefix = `${DEVICE_SUBSCRIPTION_PREFIX}${recipient.appIdentifier}:`
    const subscriptions: DeviceSubscription[] = []
    const seen = new Set<string>()

    // The cap applies after the check, so unverified devices cannot crowd out a verified one.
    for (const propertyKey of Object.keys(personProperties).sort()) {
        if (!propertyKey.startsWith(devicePrefix)) {
            continue
        }
        const value = personProperties[propertyKey]
        if (!value || typeof value !== 'string') {
            continue
        }
        // Both keys end in the same token digest. Skipping an unbound device before decrypting it keeps a person
        // with many public registrations cheap to send to.
        const bindingKey = DEVICE_BINDING_PREFIX + propertyKey.slice(DEVICE_SUBSCRIPTION_PREFIX.length)
        const binding = personProperties[bindingKey]
        if (typeof binding !== 'string' || !DEVICE_BINDING_PATTERN.test(binding)) {
            continue
        }
        let token: string | undefined
        try {
            token = encryptedFields.decrypt(value)
        } catch {
            continue
        }
        if (!token || seen.has(token) || deviceSubscriptionKey(recipient.appIdentifier, token) !== propertyKey) {
            continue
        }
        if (!bindingMatches(binding, { ...recipient, token }, bindingKeys)) {
            continue
        }
        seen.add(token)
        subscriptions.push({ propertyKeys: [propertyKey], token })
        if (subscriptions.length >= MAX_DEVICE_TOKENS_PER_APP) {
            break
        }
    }
    return subscriptions
}

/**
 * Every device token registered for this person and app.
 *
 * Two key shapes carry a token. `<prefix><app>:<digest>` holds one device each. `<prefix><app>` holds
 * a single device for the whole app, and a device is reachable there until it next registers. Both
 * are read, so a person is addressed on every device whichever shape it is stored under.
 */
export function getDevicePushSubscriptions(
    personProperties: Record<string, any> | undefined,
    appIdentifier: string,
    encryptedFields: EncryptedFields
): DeviceSubscription[] {
    return readDevicePushSubscriptions(personProperties, appIdentifier, encryptedFields, MAX_DEVICE_TOKENS_PER_APP)
}

export type DeviceBindingStatus = 'verified' | 'unbound' | 'mismatched'

export interface ClassifiedDeviceSubscription extends DeviceSubscription {
    binding: DeviceBindingStatus
}

export function classifyDevicePushSubscriptions(
    personProperties: Record<string, any> | undefined,
    recipient: { teamId: number; appIdentifier: string; distinctId: string },
    encryptedFields: EncryptedFields,
    bindingKeys: string
): ClassifiedDeviceSubscription[] {
    const subscriptions = readDevicePushSubscriptions(
        personProperties,
        recipient.appIdentifier,
        encryptedFields,
        Infinity
    )
    return subscriptions.map((subscription) => {
        const { token, propertyKeys } = subscription
        const binding = personProperties?.[deviceBindingKey(recipient.appIdentifier, token)]
        if (binding === undefined) {
            return { ...subscription, binding: 'unbound' }
        }
        const verified =
            propertyKeys.includes(deviceSubscriptionKey(recipient.appIdentifier, token)) &&
            bindingMatches(binding, { ...recipient, token }, bindingKeys)
        return { ...subscription, binding: verified ? 'verified' : 'mismatched' }
    })
}

function readDevicePushSubscriptions(
    personProperties: Record<string, any> | undefined,
    appIdentifier: string,
    encryptedFields: EncryptedFields,
    limit: number
): DeviceSubscription[] {
    if (!personProperties) {
        return []
    }

    const legacyKey = `${DEVICE_SUBSCRIPTION_PREFIX}${appIdentifier}`
    const devicePrefix = `${legacyKey}:`
    const subscriptions: DeviceSubscription[] = []
    const seen = new Map<string, DeviceSubscription>()

    // Sorted so a person over the cap keeps the same devices from one send to the next, rather than
    // a set that shifts with property insertion order.
    for (const propertyKey of Object.keys(personProperties).sort()) {
        if (propertyKey !== legacyKey && !propertyKey.startsWith(devicePrefix)) {
            continue
        }
        const value = personProperties[propertyKey]
        if (!value || typeof value !== 'string') {
            continue
        }

        // Require successful decryption. The subscription endpoint always stores this token encrypted, so a
        // value that fails to decrypt was forged directly onto the person property via a plain `$set` capture
        // event (a raw token). Ignore it rather than delivering to an unverified device.
        let token: string | null = null
        try {
            token = encryptedFields.decrypt(value) ?? null
        } catch {
            continue
        }
        if (!token) {
            continue
        }
        // One device can hold the same token under both shapes, so send once and carry both keys.
        const existing = seen.get(token)
        if (existing) {
            existing.propertyKeys.push(propertyKey)
            continue
        }
        const subscription = { propertyKeys: [propertyKey], token }
        seen.set(token, subscription)
        subscriptions.push(subscription)
        if (subscriptions.length >= limit) {
            break
        }
    }

    return subscriptions
}

/**
 * One device token for this person and app, or null.
 *
 * Kept for the `push_subscription` hog function input, whose value is a single token a template
 * reads. A person with several devices resolves to the first by key order.
 */
export function getDevicePushSubscriptionToken(
    personProperties: Record<string, any> | undefined,
    appIdentifier: string,
    encryptedFields: EncryptedFields
): string | null {
    return getDevicePushSubscriptions(personProperties, appIdentifier, encryptedFields)[0]?.token ?? null
}
