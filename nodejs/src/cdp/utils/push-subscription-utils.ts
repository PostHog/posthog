import { createHash } from 'crypto'

import { template as nativePushTemplate } from '../templates/_destinations/push/push.template'
import type { HogFunctionInvocationGlobals } from '../types'
import { EncryptedFields } from './encryption-utils'

export const NATIVE_PUSH_TEMPLATE_ID = nativePushTemplate.id

export const DEVICE_SUBSCRIPTION_PREFIX = '$device_push_subscription_'

export const MAX_DEVICE_TOKENS_PER_APP = 20

export interface DeviceSubscription {
    propertyKeys: string[]
    token: string
}

export function pushRecipientOtherThanRunPerson(
    distinctIdInput: unknown,
    globals: Pick<HogFunctionInvocationGlobals, 'event' | 'person'>
): string | null {
    const input = typeof distinctIdInput === 'string' ? distinctIdInput : ''
    const runDistinctId = runDistinctIdMatching(input, globals)
    if (runDistinctId !== undefined) {
        return null
    }
    const distinctId = input.trim()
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

export function deviceSubscriptionKey(appIdentifier: string, token: string): string {
    return `${DEVICE_SUBSCRIPTION_PREFIX}${appIdentifier}:${createHash('sha256')
        .update(token)
        .digest('hex')
        .slice(0, 16)}`
}

export function getDevicePushSubscriptions(
    personProperties: Record<string, any> | undefined,
    appIdentifier: string,
    encryptedFields: EncryptedFields
): DeviceSubscription[] {
    if (!personProperties) {
        return []
    }

    const legacyKey = `${DEVICE_SUBSCRIPTION_PREFIX}${appIdentifier}`
    const devicePrefix = `${legacyKey}:`
    const subscriptions: DeviceSubscription[] = []
    const seen = new Map<string, DeviceSubscription>()

    for (const propertyKey of Object.keys(personProperties).sort()) {
        if (propertyKey !== legacyKey && !propertyKey.startsWith(devicePrefix)) {
            continue
        }
        const value = personProperties[propertyKey]
        if (!value || typeof value !== 'string') {
            continue
        }

        let token: string | null = null
        try {
            token = encryptedFields.decrypt(value) ?? null
        } catch {
            continue
        }
        if (!token) {
            continue
        }
        const existing = seen.get(token)
        if (existing) {
            existing.propertyKeys.push(propertyKey)
            continue
        }
        const subscription = { propertyKeys: [propertyKey], token }
        seen.set(token, subscription)
        subscriptions.push(subscription)
        if (subscriptions.length >= MAX_DEVICE_TOKENS_PER_APP) {
            break
        }
    }

    return subscriptions
}

export function getDevicePushSubscriptionToken(
    personProperties: Record<string, any> | undefined,
    appIdentifier: string,
    encryptedFields: EncryptedFields
): string | null {
    return getDevicePushSubscriptions(personProperties, appIdentifier, encryptedFields)[0]?.token ?? null
}
