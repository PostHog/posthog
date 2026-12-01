import { createHash, createSign } from 'crypto'
import { DateTime } from 'luxon'
import { Counter, Histogram } from 'prom-client'
import { setTimeout as sleep } from 'timers/promises'

import {
    CyclotronInvocationQueueParametersSendPushNotificationType,
    PushNotificationPayloadType,
} from '~/cdp/schema/cyclotron'
import { RedisV2 } from '~/common/redis/redis-v2'
import { instrumented } from '~/common/tracing/tracing-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { FetchOptions, FetchResponse } from '~/common/utils/request'

import type { CyclotronJobInvocationHogFunction, CyclotronJobInvocationResult, IntegrationType } from '../../types'
import { createAddLogFunction } from '../../utils'
import { getNextRetryTime, parseRetryAfterMs } from '../../utils/cdp-fetch'
import { EncryptedFields } from '../../utils/encryption-utils'
import { createInvocationResult } from '../../utils/invocation-utils'
import {
    DeviceSubscription,
    NATIVE_PUSH_TEMPLATE_ID,
    getDevicePushSubscriptions,
    pushRecipientOtherThanRunPerson,
    runDistinctIdMatching,
} from '../../utils/push-subscription-utils'
import { IntegrationManagerService } from '../managers/integration-manager.service'
import { PersonsManagerService } from '../managers/persons-manager.service'
import { WorkflowsActivationReporter } from '../monitoring/workflows-activation-reporter'
import { MessageAssetsService } from './message-assets.service'
import {
    NormalizedPushError,
    PushPlatform,
    PushSendError,
    normalizeApnsError,
    normalizeFcmError,
} from './push-notification-errors'

const pushNotificationSentCounter = new Counter({
    name: 'push_notification_sent_total',
    help: 'Total number of push notifications successfully sent',
    labelNames: ['platform'],
})

const pushNotificationTokenPrunedCounter = new Counter({
    name: 'push_notification_token_pruned_total',
    help: 'Total number of device tokens removed after the provider reported them no longer registered',
    labelNames: ['platform'],
})

const pushNotificationFailedCounter = new Counter({
    name: 'push_notification_failed_total',
    help: 'Push notifications that failed to send, by platform and normalized failure reason.',
    labelNames: ['platform', 'reason'],
})

const pushNotificationSkippedCounter = new Counter({
    name: 'push_notification_skipped_total',
    help: 'Push sends not delivered without an outright failure, by platform and reason. no_token = the recipient never registered a device; unregistered = the provider reported the token dead and it was removed; no_person = the distinct id the step named has no person.',
    labelNames: ['platform', 'reason'],
})

const pushNotificationSendDurationMs = new Histogram({
    name: 'push_notification_send_duration_ms',
    help: 'Duration of a push send request to the provider, by platform.',
    labelNames: ['platform'],
    buckets: [10, 25, 50, 100, 200, 500, 1000, 2000, 5000, 10000],
})

const apnsProviderTokenRefreshCounter = new Counter({
    name: 'push_notification_apns_token_refresh_total',
    help: 'APNs provider tokens replaced after Apple rejected one. outcome: minted = a new token was signed; adopted = another pod had already replaced it; skipped = a refresh for this key, or the rejected token itself, is inside the refresh window.',
    labelNames: ['outcome'],
})

const pushNotificationRescheduledCounter = new Counter({
    name: 'push_notification_rescheduled_total',
    help: 'Push sends rescheduled after a transient provider failure (throttle / 5xx / network) instead of being dropped. A sustained rate for one platform means that provider is rate-limiting the sending project.',
    labelNames: ['platform'],
})

const APNS_JWT_CACHE_PREFIX = '@posthog/apns-provider-jwt/'
const APNS_JWT_TTL_SECONDS = 45 * 60

const APNS_JWT_REFRESH_PREFIX = '@posthog/apns-provider-jwt-refresh/'
const APNS_KEY_ACCEPTED_PREFIX = '@posthog/apns-key-accepted/'
const APNS_KEY_ACCEPTED_SHARE_INTERVAL_MS = 60 * 1000
const APNS_JWT_REFRESH_WINDOW_SECONDS = 20 * 60
const APNS_REJECTED_TOKEN_CODES = new Set(['InvalidProviderToken', 'ExpiredProviderToken'])
const APNS_JWT_REPLACEMENT_POLLS = 5
const APNS_JWT_REPLACEMENT_POLL_MS = 100
const APNS_JWT_FRESH_CLAIM_MS = 2000

const APNS_JWT_DROP_IF_REJECTED_SCRIPT = `
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return false
end
return current
`

function apnsJwtIssuedAtMs(jwt: string): number | null {
    try {
        const iat = parseJSON(Buffer.from(jwt.split('.')[1], 'base64url').toString()).iat
        return typeof iat === 'number' ? iat * 1000 : null
    } catch {
        return null
    }
}
const APNS_IDLE_TIMEOUT_MS = 60 * 60 * 1000

const APNS_JWT_LOCAL_CACHE_MAX = 500

const MAX_PUSH_CHANNELS = 10

function stringifyBody(body: unknown): string {
    return typeof body === 'string' ? body : JSON.stringify(body)
}

const PUSH_CORRELATION_KEY = 'posthog'

function pushCorrelationData(invocation: CyclotronJobInvocationHogFunction): Record<string, string> {
    const correlation: Record<string, string> = {
        workflow_id: invocation.functionId,
        invocation_id: invocation.id,
    }
    if (invocation.state.actionId) {
        correlation.action_id = invocation.state.actionId
    }
    if (invocation.parentRunId) {
        correlation.parent_run_id = invocation.parentRunId
    }
    return { [PUSH_CORRELATION_KEY]: JSON.stringify(correlation) }
}

function longestRetriableFailure(current: PushSendError | undefined, candidate: Error): PushSendError | undefined {
    if (!(candidate instanceof PushSendError) || !candidate.retriable) {
        return current
    }
    if (!current) {
        return candidate
    }
    return (candidate.retryAfterMs ?? 0) > (current.retryAfterMs ?? 0) ? candidate : current
}

function reportPartialDeviceFailures(failures: PushSendError[], addLog: ReturnType<typeof createAddLogFunction>): void {
    for (const failure of failures) {
        pushNotificationFailedCounter.labels({ platform: failure.platform, reason: failure.reason }).inc()
        addLog(failure.level, failure.message)
    }
}

function pushSendError(platform: PushPlatform, err: NormalizedPushError, retryAfterMs?: number): PushSendError {
    const message = err.code ? `${err.message} [${err.code}]` : err.message
    return new PushSendError(message, platform, err.reason, err.level, err.retriable, err.code, retryAfterMs)
}

class ApnsTokenRejectionError extends PushSendError {
    constructor(message: string, code: string, retryAfterMs: number | undefined) {
        super(message, 'apns', 'auth_error', 'warn', true, code, retryAfterMs)
    }
}

function retriableTokenRejection(error: PushSendError): PushSendError {
    if (!error.code || !APNS_REJECTED_TOKEN_CODES.has(error.code)) {
        return error
    }
    return new ApnsTokenRejectionError(
        `APNs rejected the provider token, although this key delivered notifications in the last 20 minutes, so the integration credentials are likely fine. [${error.code}]`,
        error.code,
        error.retryAfterMs
    )
}

type PushQueueMetadata = { tries?: number; apnsAcceptedKeys?: string[] }

type PushRecipient = {
    distinctId: string
    personId: string | undefined
    properties: Record<string, any> | undefined
    isRunPerson: boolean
}

export type PushNotificationFetchUtils = {
    trackedFetch: (args: { url: string; fetchParams: FetchOptions; templateId: string; teamId?: number }) => Promise<{
        fetchError: Error | null
        fetchResponse: FetchResponse | null
        fetchDuration: number
    }>
    maxFetchTimeoutMs: number
    maxRetries: number
    backoffBaseMs: number
    backoffMaxMs: number
}

export class PushNotificationService {
    constructor(
        private integrationManager: IntegrationManagerService,
        private encryptedFields: EncryptedFields,
        private fetchUtils: PushNotificationFetchUtils,
        private valkey: RedisV2,
        private personsManager: PersonsManagerService,
        private workflowsActivationReporter: Pick<WorkflowsActivationReporter, 'reportPushSent'>,
        private messageAssetsService?: MessageAssetsService
    ) {}

    private apnsJwtLocalCache = new Map<string, { jwt: string; expiresAtMs: number }>()
    private apnsJwtInFlight = new Map<string, Promise<string>>()
    private apnsKeyAcceptedAtMs = new Map<string, { acceptedAtMs: number; sharedAtMs: number }>()

    @instrumented('push-notification.executeSendPushNotification')
    async executeSendPushNotification(
        invocation: CyclotronJobInvocationHogFunction,
        isTest = false
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        if (invocation.queueParameters?.type !== 'sendPushNotification') {
            throw new Error('Bad invocation')
        }

        const queueParams = invocation.queueParameters as CyclotronInvocationQueueParametersSendPushNotificationType
        const params: CyclotronInvocationQueueParametersSendPushNotificationType = {
            ...queueParams,
            payload: {
                ...queueParams.payload,
                data: { ...(queueParams.payload?.data ?? {}), ...pushCorrelationData(invocation) },
            },
        }
        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(invocation, {}, { finished: true })
        const addLog = createAddLogFunction(result.logs)

        const metadata = (invocation.queueMetadata as PushQueueMetadata) || {}
        const tries = metadata.tries ?? 0

        const pushMetric = (metricName: 'push_sent' | 'push_skipped' | 'push_failed', count: number): void => {
            if (count <= 0 || isTest) {
                return
            }
            result.metrics.push({
                team_id: invocation.teamId,
                app_source_id: invocation.parentRunId ?? invocation.functionId,
                instance_id: invocation.state.actionId || invocation.id,
                metric_kind: 'push',
                metric_name: metricName,
                count,
            })
        }

        const uniqueIntegrationIds = [...new Set(params.integrationIds)]
        const integrationIds = uniqueIntegrationIds.slice(0, MAX_PUSH_CHANNELS)
        if (uniqueIntegrationIds.length > MAX_PUSH_CHANNELS) {
            addLog(
                'warn',
                `Push notification has ${uniqueIntegrationIds.length} channels; only the first ${MAX_PUSH_CHANNELS} will be delivered.`
            )
        }

        let successCount = 0
        let skippedCount = 0
        let otherErrorCount = 0
        const errors: PushSendError[] = []
        let firstError: string | undefined
        const skipMessages: string[] = []
        const deliveredPlatforms = new Set<string>()
        const apnsAcceptedKeys = new Set(metadata.apnsAcceptedKeys ?? [])
        let recipient: PushRecipient | null
        try {
            recipient = await this.resolveRecipient(invocation, params)
        } catch (error) {
            if (tries >= this.fetchUtils.maxRetries) {
                throw error
            }
            const nextTries = tries + 1
            result.invocation.queueParameters = invocation.queueParameters
            result.invocation.queueMetadata = { ...metadata, tries: nextTries }
            result.invocation.queuePriority = nextTries
            result.invocation.queueScheduledAt = getNextRetryTime(
                this.fetchUtils.backoffBaseMs,
                this.fetchUtils.backoffMaxMs,
                nextTries
            )
            result.finished = false
            addLog(
                'warn',
                `Could not look up the person for distinct_id: ${params.distinctId.trim()}; retrying (attempt ${nextTries}/${this.fetchUtils.maxRetries}).`
            )
            return result
        }
        if (!recipient) {
            addLog('warn', `No person found for distinct_id: ${params.distinctId.trim()}; push notification skipped.`)
            pushNotificationSkippedCounter.labels({ platform: 'unknown', reason: 'no_person' }).inc()
        }
        for (const integrationId of integrationIds) {
            if (!recipient) {
                skippedCount++
                continue
            }
            try {
                const integration = await this.integrationManager.get(integrationId)
                if (!integration || integration.team_id !== invocation.teamId) {
                    throw new Error('Push notification integration not found')
                }
                const decryptFailures = await this.integrationManager.getDecryptFailures([integrationId])
                if ((decryptFailures[integrationId]?.length ?? 0) > 0) {
                    throw new Error(
                        'The push notification integration could not be decrypted. Reconnect the integration.'
                    )
                }

                let sent: boolean
                if (integration.kind === 'firebase') {
                    sent = await this.executeFcm(result, params, integration, invocation, recipient, skipMessages)
                } else if (integration.kind === 'apns') {
                    sent = await this.executeApns(
                        result,
                        params,
                        integration,
                        invocation,
                        recipient,
                        apnsAcceptedKeys,
                        skipMessages
                    )
                } else {
                    throw new Error(`Unsupported push integration kind: ${integration.kind}`)
                }

                if (sent) {
                    successCount++
                    deliveredPlatforms.add(integration.kind === 'firebase' ? 'Firebase' : 'APNs')
                } else {
                    skippedCount++
                }
            } catch (error) {
                firstError = firstError ?? error.message
                if (error instanceof PushSendError) {
                    errors.push(error)
                    addLog(error.level, error.message)
                } else {
                    otherErrorCount++
                    addLog('error', error.message)
                }
            }
        }

        const skipLogLevel = successCount > 0 ? 'info' : 'warn'
        for (const message of skipMessages) {
            addLog(skipLogLevel, message)
        }

        const errorCount = errors.length + otherErrorCount
        const success = successCount > 0 || errorCount === 0
        const retriableErrors = errors.filter((e) => e.retriable)

        if (!success && retriableErrors.length > 0 && tries < this.fetchUtils.maxRetries) {
            const nextTries = tries + 1
            result.invocation.queueParameters = invocation.queueParameters
            result.invocation.queueMetadata = {
                ...metadata,
                tries: nextTries,
                ...(apnsAcceptedKeys.size > 0 ? { apnsAcceptedKeys: [...apnsAcceptedKeys] } : {}),
            }
            result.invocation.queuePriority = nextTries
            const retryAfterValues = retriableErrors
                .map((e) => e.retryAfterMs)
                .filter((ms): ms is number => ms !== undefined)
            result.invocation.queueScheduledAt =
                retryAfterValues.length > 0
                    ? DateTime.utc().plus({ milliseconds: Math.max(...retryAfterValues) })
                    : getNextRetryTime(this.fetchUtils.backoffBaseMs, this.fetchUtils.backoffMaxMs, nextTries)
            result.finished = false
            for (const platform of new Set(retriableErrors.map((e) => e.platform))) {
                pushNotificationRescheduledCounter.labels({ platform }).inc()
            }
            addLog(
                'warn',
                `Push notification throttled or temporarily unavailable; retrying (attempt ${nextTries}/${this.fetchUtils.maxRetries}).`
            )
            return result
        }

        pushMetric('push_sent', successCount)
        if (successCount > 0 && !isTest && 'hogFlow' in invocation) {
            void this.workflowsActivationReporter.reportPushSent(invocation.teamId, invocation.functionId)
        }
        pushMetric('push_skipped', skippedCount)
        pushMetric('push_failed', errorCount)

        result.deliveredToRecipient = successCount > 0

        if (this.messageAssetsService && recipient && successCount > 0 && !isTest) {
            try {
                const assetRow = this.messageAssetsService.buildRowForPush(
                    invocation,
                    params,
                    [...deliveredPlatforms],
                    { distinctId: recipient.distinctId, personId: recipient.personId }
                )
                if (assetRow) {
                    result.messageAssets.push(assetRow)
                }
            } catch (err) {
                addLog('warn', 'The notification was delivered but could not be captured for the Assets tab.')
                logger.warn('⚠️', `failed to capture a sent push notification: ${err}`, { error: String(err) })
            }
        }
        for (const error of errors) {
            pushNotificationFailedCounter.labels({ platform: error.platform, reason: error.reason }).inc()
        }
        if (otherErrorCount > 0) {
            pushNotificationFailedCounter.labels({ platform: 'unknown', reason: 'unknown' }).inc(otherErrorCount)
        }
        if (!success) {
            result.error = firstError
        }
        result.invocation.state.vmState!.stack.push({ success, error: success ? null : (firstError ?? null) })
        result.execResult = { delivered: successCount, skipped: skippedCount, failed: errorCount }

        return result
    }

    private async resolveRecipient(
        invocation: CyclotronJobInvocationHogFunction,
        params: CyclotronInvocationQueueParametersSendPushNotificationType
    ): Promise<PushRecipient | null> {
        const { event, person } = invocation.state.globals
        const isWorkflowPushStep =
            !!invocation.state.actionId && invocation.hogFunction.template_id === NATIVE_PUSH_TEMPLATE_ID
        const distinctId = isWorkflowPushStep
            ? pushRecipientOtherThanRunPerson(params.distinctId, invocation.state.globals)
            : null
        if (!distinctId) {
            return {
                distinctId:
                    runDistinctIdMatching(params.distinctId, invocation.state.globals) ??
                    (event.distinct_id || person?.distinct_id || ''),
                personId: person?.id,
                properties: person?.properties,
                isRunPerson: true,
            }
        }
        const named = await this.personsManager.getCyclotronPerson(invocation.teamId, distinctId, 'distinct_id', {
            forceFresh: true,
        })
        if (!named) {
            return null
        }
        return { distinctId, personId: named.id, properties: named.properties, isRunPerson: false }
    }

    private async executeFcm(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersSendPushNotificationType,
        integration: IntegrationType,
        invocation: CyclotronJobInvocationHogFunction,
        recipient: PushRecipient,
        skipMessages: string[]
    ): Promise<boolean> {
        const addLog = createAddLogFunction(result.logs)

        const projectId = integration.config.project_id
        const accessToken = integration.sensitive_config.access_token
        if (!projectId || !accessToken) {
            throw new Error('Firebase integration is missing project_id or access_token')
        }

        const subscriptions = getDevicePushSubscriptions(recipient.properties, projectId, this.encryptedFields)

        if (subscriptions.length === 0) {
            skipMessages.push(`No active FCM device token found for distinct_id: ${recipient.distinctId}`)
            pushNotificationSkippedCounter.labels({ platform: 'fcm', reason: 'no_token' }).inc()
            return false
        }

        const url = `https://fcm.googleapis.com/v1/projects/${projectId}/messages:send`
        const templateId = result.invocation.hogFunction.template_id ?? 'unknown'

        let delivered = 0
        let retriableFailure: PushSendError | undefined
        const failures: PushSendError[] = []

        for (const subscription of subscriptions) {
            const outcome = await this.sendOneFcm(result, params, subscription, url, accessToken, templateId, addLog)
            if (outcome.sent) {
                delivered++
            } else if (outcome.unregistered) {
                this.pruneDeviceToken(result, invocation, recipient, subscription.propertyKeys, 'fcm')
                addLog('warn', `FCM: ${outcome.message}`)
            } else if (outcome.error) {
                failures.push(outcome.error)
                retriableFailure = longestRetriableFailure(retriableFailure, outcome.error)
            }
        }

        if (delivered > 0) {
            addLog('info', `Push notification accepted by FCM for ${delivered} of ${subscriptions.length} device(s).`)
            reportPartialDeviceFailures(failures, addLog)
            return true
        }

        const failure = retriableFailure ?? failures.at(-1)
        if (failure) {
            throw failure
        }

        return false
    }

    private async sendOneFcm(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersSendPushNotificationType,
        subscription: DeviceSubscription,
        url: string,
        accessToken: string,
        templateId: string,
        addLog: ReturnType<typeof createAddLogFunction>
    ): Promise<{ sent: boolean; unregistered?: boolean; message?: string; error?: PushSendError }> {
        const fetchParams: FetchOptions = {
            method: 'POST',
            headers: {
                Authorization: `Bearer ${accessToken}`,
                'Content-Type': 'application/json',
            },
            body: JSON.stringify(this.buildFcmMessage(subscription.token, params.payload)),
        }

        if (params.timeoutMs !== undefined) {
            fetchParams.timeoutMs = Math.min(params.timeoutMs, this.fetchUtils.maxFetchTimeoutMs)
        }

        const { fetchError, fetchResponse, fetchDuration } = await this.fetchUtils.trackedFetch({
            url,
            fetchParams,
            templateId,
            teamId: result.invocation.teamId,
        })

        result.invocation.state.timings.push({
            kind: 'async_function',
            duration_ms: fetchDuration,
        })

        let body: unknown = undefined
        try {
            body = await fetchResponse?.text()
            if (typeof body === 'string') {
                try {
                    body = parseJSON(body)
                } catch {}
            }
        } catch (e) {
            addLog('error', `Failed to parse response body: ${e.message}`)
        }

        const status = fetchResponse?.status
        pushNotificationSendDurationMs.labels({ platform: 'fcm' }).observe(fetchDuration)

        if (!fetchResponse || (status && status >= 400)) {
            const err = normalizeFcmError(status, body, fetchError)
            if (result.invocation.hogFunction.metadata?.sensitive !== true) {
                addLog('debug', `FCM response ${status ?? '(none)'}: ${stringifyBody(body)}`)
            }
            if (err.unregistered) {
                return { sent: false, unregistered: true, message: err.message }
            }
            return { sent: false, error: pushSendError('fcm', err, parseRetryAfterMs(fetchResponse)) }
        }

        pushNotificationSentCounter.labels({ platform: 'fcm' }).inc()
        return { sent: true }
    }

    private async executeApns(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersSendPushNotificationType,
        integration: IntegrationType,
        invocation: CyclotronJobInvocationHogFunction,
        recipient: PushRecipient,
        apnsAcceptedKeys: Set<string>,
        skipMessages: string[]
    ): Promise<boolean> {
        const addLog = createAddLogFunction(result.logs)

        const signingKey = integration.sensitive_config.signing_key
        const keyId = integration.config.key_id
        const appleTeamId = integration.config.team_id
        const bundleId = integration.config.bundle_id
        if (!signingKey || !keyId || !appleTeamId || !bundleId) {
            throw new Error('APNS integration is missing required fields: signing_key, key_id, team_id, or bundle_id')
        }

        const subscriptions = getDevicePushSubscriptions(recipient.properties, bundleId, this.encryptedFields)

        if (subscriptions.length === 0) {
            skipMessages.push(`No active APNS device token found for distinct_id: ${recipient.distinctId}`)
            pushNotificationSkippedCounter.labels({ platform: 'apns', reason: 'no_token' }).inc()
            return false
        }

        let jwt = await this.generateApnsJwt(appleTeamId, keyId, signingKey)
        const keyFingerprint = this.apnsKeyFingerprint(appleTeamId, keyId, signingKey)
        const keyRef = keyFingerprint.slice(0, 16)
        const apnsHost =
            integration.config.environment === 'sandbox' ? 'api.sandbox.push.apple.com' : 'api.push.apple.com'
        const templateId = result.invocation.hogFunction.template_id ?? 'unknown'

        let delivered = 0
        let retriableFailure: PushSendError | undefined
        const failures: PushSendError[] = []
        let tokenRefreshed = false

        for (const subscription of subscriptions) {
            let outcome = await this.sendOneApns(
                result,
                params,
                subscription,
                { apnsHost, bundleId, jwt, templateId, appleTeamId },
                addLog
            )
            if (outcome.error?.code && APNS_REJECTED_TOKEN_CODES.has(outcome.error.code)) {
                const refreshed = tokenRefreshed ? null : await this.refreshApnsJwt(appleTeamId, keyId, signingKey, jwt)
                tokenRefreshed = true
                if (refreshed) {
                    jwt = refreshed
                }
                addLog(
                    'warn',
                    refreshed
                        ? 'APNs rejected the provider token. Retrying once with a new token.'
                        : 'APNs rejected the provider token. Retrying once.'
                )
                outcome = await this.sendOneApns(
                    result,
                    params,
                    subscription,
                    { apnsHost, bundleId, jwt, templateId, appleTeamId },
                    addLog
                )
            }
            if (outcome.sent) {
                delivered++
                this.rememberApnsKeyAccepted(keyFingerprint)
            } else if (outcome.unregistered) {
                this.pruneDeviceToken(result, invocation, recipient, subscription.propertyKeys, 'apns')
                addLog('warn', `APNs: ${outcome.message}`)
            } else if (outcome.error) {
                const keyAccepted =
                    !!outcome.error.code &&
                    APNS_REJECTED_TOKEN_CODES.has(outcome.error.code) &&
                    (apnsAcceptedKeys.has(keyRef) || (await this.apnsKeyAcceptedRecently(keyFingerprint)))
                const error = keyAccepted ? retriableTokenRejection(outcome.error) : outcome.error
                if (error instanceof ApnsTokenRejectionError) {
                    apnsAcceptedKeys.add(keyRef)
                }
                failures.push(error)
                retriableFailure = longestRetriableFailure(retriableFailure, error)
            }
        }

        if (delivered > 0) {
            addLog('info', `Push notification accepted by APNs for ${delivered} of ${subscriptions.length} device(s).`)
            reportPartialDeviceFailures(failures, addLog)
            return true
        }

        const failure = retriableFailure ?? failures.at(-1)
        if (failure) {
            throw failure
        }

        return false
    }

    private async sendOneApns(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        params: CyclotronInvocationQueueParametersSendPushNotificationType,
        subscription: DeviceSubscription,
        apns: { apnsHost: string; bundleId: string; jwt: string; templateId: string; appleTeamId: string },
        addLog: ReturnType<typeof createAddLogFunction>
    ): Promise<{ sent: boolean; unregistered?: boolean; message?: string; error?: PushSendError }> {
        const payload = params.payload
        const silent = payload.delivery === 'silent'
        const headers: Record<string, string> = {
            Authorization: `bearer ${apns.jwt}`,
            'apns-topic': apns.bundleId,
            'apns-push-type': silent ? 'background' : 'alert',
        }
        if (payload.collapseKey) {
            headers['apns-collapse-id'] = payload.collapseKey
        }
        if (payload.ttlSeconds !== undefined) {
            headers['apns-expiration'] = String(Math.floor(Date.now() / 1000) + payload.ttlSeconds)
        }
        if (silent) {
            headers['apns-priority'] = '5'
        } else if (payload.apns?.interruptionLevel) {
            headers['apns-priority'] = payload.apns.interruptionLevel === 'passive' ? '5' : '10'
        }

        const fetchParams: FetchOptions = {
            method: 'POST',
            headers,
            body: JSON.stringify(this.buildApnsPayload(payload)),
            allowH2: true,
            http2IdleTimeoutMs: APNS_IDLE_TIMEOUT_MS,
            http2ConnectionGroup: `apns:${apns.appleTeamId}`,
        }

        if (params.timeoutMs !== undefined) {
            fetchParams.timeoutMs = Math.min(params.timeoutMs, this.fetchUtils.maxFetchTimeoutMs)
        }

        const { fetchError, fetchResponse, fetchDuration } = await this.fetchUtils.trackedFetch({
            url: `https://${apns.apnsHost}/3/device/${subscription.token}`,
            fetchParams,
            templateId: apns.templateId,
            teamId: result.invocation.teamId,
        })

        result.invocation.state.timings.push({
            kind: 'async_function',
            duration_ms: fetchDuration,
        })

        let body: unknown = undefined
        try {
            body = await fetchResponse?.text()
            if (typeof body === 'string' && body.length > 0) {
                try {
                    body = parseJSON(body)
                } catch {}
            }
        } catch (e) {
            addLog('error', `Failed to parse response body: ${e.message}`)
        }

        const status = fetchResponse?.status
        pushNotificationSendDurationMs.labels({ platform: 'apns' }).observe(fetchDuration)

        if (!fetchResponse || (status && status >= 400)) {
            const err = normalizeApnsError(status, body, fetchError)
            if (result.invocation.hogFunction.metadata?.sensitive !== true) {
                addLog('debug', `APNs response ${status ?? '(none)'}: ${stringifyBody(body)}`)
            }
            if (err.unregistered) {
                return { sent: false, unregistered: true, message: err.message }
            }
            return { sent: false, error: pushSendError('apns', err, parseRetryAfterMs(fetchResponse)) }
        }

        pushNotificationSentCounter.labels({ platform: 'apns' }).inc()
        return { sent: true }
    }

    private apnsKeyFingerprint(teamId: string, keyId: string, signingKey: string): string {
        return createHash('sha256').update(`${teamId}:${keyId}:${signingKey}`).digest('hex')
    }

    private async generateApnsJwt(teamId: string, keyId: string, signingKey: string): Promise<string> {
        const cacheKey = `${APNS_JWT_CACHE_PREFIX}${this.apnsKeyFingerprint(teamId, keyId, signingKey)}`

        const inFlight = this.apnsJwtInFlight.get(cacheKey)
        if (inFlight) {
            return inFlight
        }
        const lookup = this.resolveApnsJwt(cacheKey, teamId, keyId, signingKey).finally(() =>
            this.apnsJwtInFlight.delete(cacheKey)
        )
        this.apnsJwtInFlight.set(cacheKey, lookup)
        return lookup
    }

    private async refreshApnsJwt(
        teamId: string,
        keyId: string,
        signingKey: string,
        rejectedJwt: string
    ): Promise<string | null> {
        const fingerprint = this.apnsKeyFingerprint(teamId, keyId, signingKey)
        const cacheKey = `${APNS_JWT_CACHE_PREFIX}${fingerprint}`

        const replacement = await this.readReplacementApnsJwt(cacheKey, rejectedJwt)
        if (replacement) {
            return replacement
        }

        const rejectedIssuedAtMs = apnsJwtIssuedAtMs(rejectedJwt)
        if (rejectedIssuedAtMs !== null && Date.now() - rejectedIssuedAtMs < APNS_JWT_REFRESH_WINDOW_SECONDS * 1000) {
            apnsProviderTokenRefreshCounter.labels({ outcome: 'skipped' }).inc()
            return null
        }

        const refreshKey = `${APNS_JWT_REFRESH_PREFIX}${fingerprint}`
        const claimed = await this.valkey.useClient({ name: 'apns-jwt-refresh', failOpen: true }, (client) =>
            client.set(refreshKey, String(Date.now()), 'EX', APNS_JWT_REFRESH_WINDOW_SECONDS, 'NX')
        )
        if (claimed !== 'OK') {
            const claimedAtMs = Number(
                await this.valkey.useClient({ name: 'apns-jwt-refresh-read', failOpen: true }, (client) =>
                    client.get(refreshKey)
                )
            )
            const polls = Date.now() - claimedAtMs < APNS_JWT_FRESH_CLAIM_MS ? APNS_JWT_REPLACEMENT_POLLS : 0
            for (let attempt = 0; attempt < polls; attempt++) {
                await sleep(APNS_JWT_REPLACEMENT_POLL_MS)
                const adopted = await this.readReplacementApnsJwt(cacheKey, rejectedJwt)
                if (adopted) {
                    return adopted
                }
            }
            apnsProviderTokenRefreshCounter.labels({ outcome: 'skipped' }).inc()
            return null
        }

        if (this.apnsJwtLocalCache.get(cacheKey)?.jwt === rejectedJwt) {
            this.apnsJwtLocalCache.delete(cacheKey)
        }
        const current = await this.valkey.useClient({ name: 'apns-jwt-drop', failOpen: true }, (client) =>
            client.eval(APNS_JWT_DROP_IF_REJECTED_SCRIPT, 1, cacheKey, rejectedJwt)
        )
        if (typeof current === 'string' && current !== rejectedJwt) {
            this.rememberApnsJwtLocally(cacheKey, current)
            apnsProviderTokenRefreshCounter.labels({ outcome: 'adopted' }).inc()
            return current
        }

        const jwt = await this.generateApnsJwt(teamId, keyId, signingKey)
        if (jwt === rejectedJwt) {
            return null
        }
        apnsProviderTokenRefreshCounter.labels({ outcome: 'minted' }).inc()
        return jwt
    }

    private async readReplacementApnsJwt(cacheKey: string, rejectedJwt: string): Promise<string | null> {
        const current = await this.valkey.useClient({ name: 'apns-jwt-read', failOpen: true }, (client) =>
            client.get(cacheKey)
        )
        if (!current || current === rejectedJwt) {
            return null
        }
        this.rememberApnsJwtLocally(cacheKey, current)
        apnsProviderTokenRefreshCounter.labels({ outcome: 'adopted' }).inc()
        return current
    }

    private async resolveApnsJwt(cacheKey: string, teamId: string, keyId: string, signingKey: string): Promise<string> {
        const cached = await this.valkey.useClient({ name: 'apns-jwt-read', failOpen: true }, (client) =>
            client.get(cacheKey)
        )
        if (cached) {
            if (this.apnsJwtLocalCache.get(cacheKey)?.jwt !== cached) {
                this.rememberApnsJwtLocally(cacheKey, cached)
            }
            return cached
        }

        const local = this.apnsJwtLocalCache.get(cacheKey)
        if (local && local.expiresAtMs > Date.now()) {
            return local.jwt
        }

        const header = Buffer.from(JSON.stringify({ alg: 'ES256', kid: keyId })).toString('base64url')
        const now = Math.floor(Date.now() / 1000)
        const claims = Buffer.from(JSON.stringify({ iss: teamId, iat: now })).toString('base64url')
        const signingInput = `${header}.${claims}`
        const sign = createSign('SHA256')
        sign.update(signingInput)
        const signature = sign.sign({ key: signingKey, dsaEncoding: 'ieee-p1363' }, 'base64url')
        const minted = `${signingInput}.${signature}`

        const stored = await this.valkey.useClient({ name: 'apns-jwt-write', failOpen: true }, (client) =>
            client.set(cacheKey, minted, 'EX', APNS_JWT_TTL_SECONDS, 'NX')
        )
        let jwt = minted
        if (stored !== 'OK') {
            const winner = await this.valkey.useClient({ name: 'apns-jwt-read', failOpen: true }, (client) =>
                client.get(cacheKey)
            )
            jwt = winner ?? minted
        }
        this.rememberApnsJwtLocally(cacheKey, jwt)
        return jwt
    }

    private rememberApnsKeyAccepted(fingerprint: string): void {
        const nowMs = Date.now()
        let sharedAtMs = this.apnsKeyAcceptedAtMs.get(fingerprint)?.sharedAtMs ?? 0
        if (nowMs - sharedAtMs >= APNS_KEY_ACCEPTED_SHARE_INTERVAL_MS) {
            sharedAtMs = nowMs
            void this.valkey.useClient({ name: 'apns-key-accepted-write', failOpen: true }, (client) =>
                client.set(`${APNS_KEY_ACCEPTED_PREFIX}${fingerprint}`, '1', 'EX', APNS_JWT_REFRESH_WINDOW_SECONDS)
            )
        }
        this.apnsKeyAcceptedAtMs.delete(fingerprint)
        this.apnsKeyAcceptedAtMs.set(fingerprint, { acceptedAtMs: nowMs, sharedAtMs })
        if (this.apnsKeyAcceptedAtMs.size > APNS_JWT_LOCAL_CACHE_MAX) {
            const oldest = this.apnsKeyAcceptedAtMs.keys().next().value
            if (oldest !== undefined) {
                this.apnsKeyAcceptedAtMs.delete(oldest)
            }
        }
    }

    private async apnsKeyAcceptedRecently(fingerprint: string): Promise<boolean> {
        const acceptedAtMs = this.apnsKeyAcceptedAtMs.get(fingerprint)?.acceptedAtMs
        if (acceptedAtMs !== undefined && Date.now() - acceptedAtMs < APNS_JWT_REFRESH_WINDOW_SECONDS * 1000) {
            return true
        }
        const shared = await this.valkey.useClient({ name: 'apns-key-accepted-read', failOpen: true }, (client) =>
            client.get(`${APNS_KEY_ACCEPTED_PREFIX}${fingerprint}`)
        )
        return shared !== null && shared !== undefined
    }

    private rememberApnsJwtLocally(cacheKey: string, jwt: string): void {
        const nowMs = Date.now()
        const issuedAtMs = apnsJwtIssuedAtMs(jwt) ?? nowMs
        this.apnsJwtLocalCache.set(cacheKey, { jwt, expiresAtMs: issuedAtMs + APNS_JWT_TTL_SECONDS * 1000 })

        if (this.apnsJwtLocalCache.size <= APNS_JWT_LOCAL_CACHE_MAX) {
            return
        }
        for (const [key, entry] of this.apnsJwtLocalCache) {
            if (entry.expiresAtMs <= nowMs) {
                this.apnsJwtLocalCache.delete(key)
            }
        }
        for (const key of this.apnsJwtLocalCache.keys()) {
            if (this.apnsJwtLocalCache.size <= APNS_JWT_LOCAL_CACHE_MAX) {
                break
            }
            this.apnsJwtLocalCache.delete(key)
        }
    }

    private buildApnsPayload(payload: PushNotificationPayloadType): Record<string, unknown> {
        if (payload.delivery === 'silent') {
            return { ...(payload.data ?? {}), aps: { 'content-available': 1 } }
        }
        const alert: Record<string, unknown> = { title: payload.title ?? '' }
        if (payload.body) {
            alert.body = payload.body
        }
        if (payload.apns?.subtitle) {
            alert.subtitle = payload.apns.subtitle
        }

        const aps: Record<string, unknown> = { alert }

        if (payload.apns) {
            if (payload.apns.sound) {
                aps.sound = payload.apns.sound
            }
            if (payload.apns.badge !== undefined) {
                aps.badge = payload.apns.badge
            }
            if (payload.apns.category) {
                aps.category = payload.apns.category
            }
            if (payload.apns.threadId) {
                aps['thread-id'] = payload.apns.threadId
            }
            if (payload.apns.interruptionLevel) {
                aps['interruption-level'] = payload.apns.interruptionLevel
            }
            if (payload.apns.relevanceScore !== undefined) {
                aps['relevance-score'] = payload.apns.relevanceScore
            }
            if (payload.apns.contentAvailable) {
                aps['content-available'] = 1
            }
            if (payload.apns.mutableContent || payload.image) {
                aps['mutable-content'] = 1
            }
            if (payload.apns.targetContentId) {
                aps['target-content-id'] = payload.apns.targetContentId
            }
        } else if (payload.image) {
            aps['mutable-content'] = 1
        }

        const result: Record<string, unknown> = { ...(payload.data ?? {}), aps }

        if (payload.image) {
            result['image_url'] = payload.image
        }

        return result
    }

    private pruneDeviceToken(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        invocation: CyclotronJobInvocationHogFunction,
        recipient: PushRecipient,
        propertyKeys: string[],
        platform: 'fcm' | 'apns'
    ): void {
        result.capturedPostHogEvents.push({
            team_id: invocation.teamId,
            event: '$set',
            distinct_id: recipient.distinctId,
            timestamp: new Date().toISOString(),
            properties: { $unset: propertyKeys },
        })
        if (recipient.properties) {
            const properties = { ...recipient.properties }
            for (const propertyKey of propertyKeys) {
                delete properties[propertyKey]
            }
            recipient.properties = properties
        }
        const globals = result.invocation.state.globals
        if (recipient.isRunPerson && globals.person?.properties) {
            globals.person = { ...globals.person, properties: recipient.properties ?? {} }
        }
        pushNotificationTokenPrunedCounter.labels({ platform }).inc()
        pushNotificationSkippedCounter.labels({ platform, reason: 'unregistered' }).inc()
    }

    private buildFcmMessage(token: string, payload: PushNotificationPayloadType): Record<string, unknown> {
        const delivery = payload.delivery ?? 'notification'
        const message: Record<string, unknown> = { token }

        if (delivery === 'notification') {
            const notification: Record<string, string> = { title: payload.title ?? '' }
            if (payload.body) {
                notification.body = payload.body
            }
            if (payload.image) {
                notification.image = payload.image
            }
            message.notification = notification
        }

        if (payload.data) {
            message.data = payload.data
        }

        if (payload.android || payload.collapseKey || payload.ttlSeconds !== undefined) {
            const android: Record<string, unknown> = {}
            if (payload.collapseKey) {
                android.collapse_key = payload.collapseKey
            }
            if (payload.ttlSeconds !== undefined) {
                android.ttl = `${payload.ttlSeconds}s`
            }
            if (payload.android) {
                if (payload.android.priority) {
                    android.priority = payload.android.priority.toUpperCase()
                }
                const androidNotification: Record<string, string> = {}
                if (payload.android.channelId) {
                    androidNotification.channel_id = payload.android.channelId
                }
                if (payload.android.sound) {
                    androidNotification.sound = payload.android.sound
                }
                if (payload.android.tag) {
                    androidNotification.tag = payload.android.tag
                }
                if (payload.android.icon) {
                    androidNotification.icon = payload.android.icon
                }
                if (payload.android.color) {
                    androidNotification.color = payload.android.color
                }
                if (payload.android.clickAction) {
                    androidNotification.click_action = payload.android.clickAction
                }
                if (delivery === 'notification' && Object.keys(androidNotification).length > 0) {
                    android.notification = androidNotification
                }
            }
            message.android = android
        }

        if (delivery === 'silent') {
            const headers: Record<string, string> = { 'apns-push-type': 'background', 'apns-priority': '5' }
            if (payload.collapseKey) {
                headers['apns-collapse-id'] = payload.collapseKey
            }
            if (payload.ttlSeconds !== undefined) {
                headers['apns-expiration'] = String(Math.floor(Date.now() / 1000) + payload.ttlSeconds)
            }
            message.apns = { headers, payload: { aps: { 'content-available': 1 } } }
            return { message }
        }

        if (payload.apns || delivery === 'android_data_only') {
            const apnsOverrides = payload.apns ?? {}
            const aps: Record<string, unknown> = {}
            if (apnsOverrides.sound) {
                aps.sound = apnsOverrides.sound
            }
            if (apnsOverrides.badge !== undefined) {
                aps.badge = apnsOverrides.badge
            }
            if (apnsOverrides.category) {
                aps.category = apnsOverrides.category
            }
            if (apnsOverrides.threadId) {
                aps['thread-id'] = apnsOverrides.threadId
            }
            if (apnsOverrides.interruptionLevel) {
                aps['interruption-level'] = apnsOverrides.interruptionLevel
            }
            if (apnsOverrides.relevanceScore !== undefined) {
                aps['relevance-score'] = apnsOverrides.relevanceScore
            }
            if (apnsOverrides.subtitle || delivery === 'android_data_only') {
                aps.alert = {
                    title: payload.title ?? '',
                    ...(payload.body ? { body: payload.body } : {}),
                    ...(apnsOverrides.subtitle ? { subtitle: apnsOverrides.subtitle } : {}),
                }
            }
            const dataOnlyImage = delivery === 'android_data_only' ? payload.image : undefined
            if (apnsOverrides.mutableContent || dataOnlyImage) {
                aps['mutable-content'] = 1
            }
            if (apnsOverrides.targetContentId) {
                aps['target-content-id'] = apnsOverrides.targetContentId
            }

            message.apns = {
                payload: { aps },
                ...(dataOnlyImage ? { fcm_options: { image: dataOnlyImage } } : {}),
            }

            if (payload.collapseKey) {
                ;(message.apns as Record<string, unknown>).headers = {
                    'apns-collapse-id': payload.collapseKey,
                }
            }
            if (payload.ttlSeconds !== undefined) {
                const headers = ((message.apns as Record<string, unknown>).headers as Record<string, string>) ?? {}
                headers['apns-expiration'] = String(Math.floor(Date.now() / 1000) + payload.ttlSeconds)
                ;(message.apns as Record<string, unknown>).headers = headers
            }
        }

        return { message }
    }
}
