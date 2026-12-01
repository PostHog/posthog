import { LogEntryLevel } from '../../types'

export type PushPlatform = 'fcm' | 'apns'

export type PushFailureReason =
    | 'unregistered'
    | 'invalid_token'
    | 'auth_error'
    | 'rate_limited'
    | 'invalid_payload'
    | 'provider_error'
    | 'network_error'
    | 'unknown'

export type NormalizedPushError = {
    reason: PushFailureReason
    code?: string
    unregistered: boolean
    retriable: boolean
    level: LogEntryLevel
    message: string
}

export class PushSendError extends Error {
    constructor(
        message: string,
        public readonly platform: PushPlatform,
        public readonly reason: PushFailureReason,
        public readonly level: LogEntryLevel,
        public readonly retriable: boolean,
        public readonly code?: string,
        public readonly retryAfterMs?: number
    ) {
        super(message)
        this.name = 'PushSendError'
    }
}

const PLATFORM_LABEL: Record<PushPlatform, string> = { fcm: 'FCM', apns: 'APNs' }

const REASON_LEVEL: Record<PushFailureReason, LogEntryLevel> = {
    unregistered: 'warn',
    invalid_token: 'error',
    auth_error: 'error',
    rate_limited: 'warn',
    invalid_payload: 'error',
    provider_error: 'warn',
    network_error: 'warn',
    unknown: 'error',
}

const REASON_RETRIABLE: Record<PushFailureReason, boolean> = {
    unregistered: false,
    invalid_token: false,
    auth_error: false,
    rate_limited: true,
    invalid_payload: false,
    provider_error: true,
    network_error: true,
    unknown: false,
}

function reasonMessage(platform: PushPlatform, reason: PushFailureReason): string {
    const provider = PLATFORM_LABEL[platform]
    switch (reason) {
        case 'unregistered':
            return 'The device is no longer reachable. The app was uninstalled or the push token expired, so the token has been removed and will not be retried.'
        case 'invalid_token':
            return `${provider} rejected the device token as invalid for this app. Check that the device registered against the same ${platform === 'fcm' ? 'Firebase project' : 'APNs topic (bundle id)'}.`
        case 'auth_error':
            return `${provider} rejected the integration credentials. Check the ${platform === 'fcm' ? 'Firebase service account key' : 'APNs signing key, key id, and team id'} in the integration settings.`
        case 'rate_limited':
            return `${provider} is rate-limiting this ${platform === 'fcm' ? 'project' : 'topic'}. The notification was not delivered on this attempt.`
        case 'invalid_payload':
            return `${provider} rejected the notification contents. Check the title, body, and any custom data on the push step.`
        case 'provider_error':
            return `${provider} had a temporary server error and could not accept the notification.`
        case 'network_error':
            return `The request to ${provider} could not be completed (network error).`
        case 'unknown':
            return `${provider} returned an unexpected error.`
    }
}

function build(platform: PushPlatform, reason: PushFailureReason, code: string | undefined): NormalizedPushError {
    return {
        reason,
        code,
        unregistered: reason === 'unregistered',
        retriable: REASON_RETRIABLE[reason],
        level: REASON_LEVEL[reason],
        message: reasonMessage(platform, reason),
    }
}

export function normalizeFcmError(
    status: number | undefined,
    body: unknown,
    fetchError: Error | null
): NormalizedPushError {
    if (fetchError && !status) {
        return build('fcm', 'network_error', undefined)
    }

    const error = (body as any)?.error
    const errorCode: string | undefined =
        error?.details?.find?.((d: any) => typeof d?.errorCode === 'string')?.errorCode ?? undefined
    const canonical: string | undefined = typeof error?.status === 'string' ? error.status : undefined
    const code = errorCode ?? canonical

    if (errorCode === 'UNREGISTERED' || canonical === 'NOT_FOUND') {
        return build('fcm', 'unregistered', code)
    }
    if (errorCode === 'SENDER_ID_MISMATCH' || errorCode === 'THIRD_PARTY_AUTH_ERROR') {
        return build('fcm', 'auth_error', code)
    }
    if (errorCode === 'QUOTA_EXCEEDED' || errorCode === 'MESSAGE_RATE_EXCEEDED' || status === 429) {
        return build('fcm', 'rate_limited', code)
    }
    if (canonical === 'UNAUTHENTICATED' || canonical === 'PERMISSION_DENIED' || status === 401 || status === 403) {
        return build('fcm', 'auth_error', code)
    }
    if (errorCode === 'INVALID_ARGUMENT' || canonical === 'INVALID_ARGUMENT' || status === 400) {
        return build('fcm', 'invalid_payload', code)
    }
    if (status !== undefined && status >= 500) {
        return build('fcm', 'provider_error', code)
    }
    return build('fcm', 'unknown', code)
}

export function normalizeApnsError(
    status: number | undefined,
    body: unknown,
    fetchError: Error | null
): NormalizedPushError {
    if (fetchError && !status) {
        return build('apns', 'network_error', undefined)
    }

    const reason: string | undefined =
        body && typeof body === 'object' && typeof (body as any).reason === 'string' ? (body as any).reason : undefined

    if (reason === 'Unregistered' || status === 410) {
        return build('apns', 'unregistered', reason)
    }
    if (reason === 'BadDeviceToken' || reason === 'DeviceTokenNotForTopic' || reason === 'MissingDeviceToken') {
        return build('apns', 'invalid_token', reason)
    }
    if (
        reason === 'InvalidProviderToken' ||
        reason === 'ExpiredProviderToken' ||
        reason === 'MissingProviderToken' ||
        reason === 'TopicDisallowed' ||
        reason === 'Forbidden'
    ) {
        return build('apns', 'auth_error', reason)
    }
    if (reason === 'TooManyRequests' || reason === 'TooManyProviderTokenUpdates' || status === 429) {
        return build('apns', 'rate_limited', reason)
    }
    if (
        reason === 'PayloadTooLarge' ||
        reason === 'PayloadEmpty' ||
        reason === 'BadExpirationDate' ||
        reason === 'BadPriority' ||
        reason === 'BadTopic'
    ) {
        return build('apns', 'invalid_payload', reason)
    }
    if (
        reason === 'InternalServerError' ||
        reason === 'ServiceUnavailable' ||
        (status !== undefined && status >= 500)
    ) {
        return build('apns', 'provider_error', reason)
    }
    return build('apns', 'unknown', reason)
}
