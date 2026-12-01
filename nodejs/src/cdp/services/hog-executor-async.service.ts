import { instrumented } from '~/common/tracing/tracing-utils'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'
import { FetchOptions } from '~/common/utils/request'
import { TeamManager } from '~/common/utils/team-manager'

import { getAsyncFunctionHandler, getRegisteredAsyncFunctionNames } from '../async-function-registry'
import '../async-functions'
import type {
    CyclotronJobInvocationHogFunction,
    CyclotronJobInvocationResult,
    HogFunctionType,
    MinimalAppMetric,
    MinimalLogEntry,
} from '../types'
import { isEmailQueue } from '../types'
import { createAddLogFunction, destinationE2eLagMsSummary } from '../utils'
import { resolveAwsSigV4Credentials, signAwsRequest } from '../utils/aws-sigv4'
import {
    MAX_FETCH_RESPONSE_BYTES,
    cdpTrackedFetch,
    fetchErrorDetail,
    getNextRetryTime,
    isFetchResponseRetriable,
    parseRetryAfterMs,
} from '../utils/cdp-fetch'
import { resolveHmacSha256Secret, signHmacSha256Request } from '../utils/hmac-sha256-signature'
import { createInvocationResult } from '../utils/invocation-utils'
import { isNonFailureStatus } from '../utils/non-failure-status-codes'
import { overrideHeaders } from '../utils/override-headers'
import { ScopedServiceJwt } from '../utils/scoped-service-jwt'
import { resolveSecretHeaders } from '../utils/secret-headers'
import { resolveStandardWebhooksKey, signStandardWebhooksRequest } from '../utils/standard-webhooks'
import { HogExecutorExecuteOptions, HogExecutorPreviousResult, HogExecutorService } from './hog-executor.service'
import { HogInputsService } from './hog-inputs.service'
import {
    EMAIL_QUEUE_PRIORITY,
    cdpEmailQueuedTotal,
    getEmailQueuePriority,
    getEmailQueuePriorityClass,
} from './messaging/email-priority'
import { EmailService } from './messaging/email.service'
import { PushNotificationService } from './messaging/push-notification.service'
import { RecipientTokensService, preferencesTokenSourceForInvocation } from './messaging/recipient-tokens.service'
import {
    SELF_LOOP_MAX_DEPTH,
    canCarrySelfLoopDepth,
    getSelfLoopDepth,
    injectSelfLoopDepth,
    isPostHogIngestUrl,
    isSelfReferentialIngestFetch,
    selfLoopGuardCounter,
} from './self-loop-guard'

export interface HogExecutorAsyncConfig {
    googleAdwordsDeveloperToken: string
    fetchRetries: number
    fetchBackoffBaseMs: number
    fetchBackoffMaxMs: number
    siteUrl: string
    internalApiBaseUrl: string
}

export interface HogExecutorAsyncDependencies {
    teamManager: TeamManager
    conversationsTicketsJwt: ScopedServiceJwt
    customerAnalyticsAccountsJwt: ScopedServiceJwt
    hogInputsService: HogInputsService
    emailService: EmailService
    recipientTokensService: RecipientTokensService
    pushNotificationService: PushNotificationService
}

export type HogExecutorExecuteAsyncOptions = HogExecutorExecuteOptions & {
    maxAsyncFunctions?: number
    maxFetchRetries?: number
    isTest?: boolean
}

export class HogExecutorAsyncService {
    constructor(
        public readonly hogExecutor: HogExecutorService,
        private config: HogExecutorAsyncConfig,
        private deps: HogExecutorAsyncDependencies
    ) {}

    @instrumented('hog-executor.executeWithAsyncFunctions')
    async executeWithAsyncFunctions(
        invocation: CyclotronJobInvocationHogFunction,
        options?: HogExecutorExecuteAsyncOptions
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        let asyncFunctionCount = 0
        const maxAsyncFunctions = options?.maxAsyncFunctions ?? 1

        const consumeInlineAsyncBudget = (): void => {
            asyncFunctionCount++
            if (asyncFunctionCount > maxAsyncFunctions) {
                throw new Error(
                    `Max async functions reached: ${maxAsyncFunctions}. This function performed too many API calls in a single execution.`
                )
            }
        }

        let result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> | null = null
        const metrics: MinimalAppMetric[] = []
        const logs: MinimalLogEntry[] = []

        while (!result || !result.finished) {
            const nextInvocation: CyclotronJobInvocationHogFunction = result?.invocation ?? invocation

            const queueParamsType = nextInvocation.queueParameters?.type
            if (['fetch', 'sendPushNotification', 'email'].includes(queueParamsType ?? '')) {
                asyncFunctionCount++

                if (result && asyncFunctionCount > maxAsyncFunctions) {
                    logger.debug('🦔', `[HogExecutor] Max async functions reached: ${maxAsyncFunctions}`)
                    break
                }

                if (queueParamsType === 'fetch') {
                    if (isEmailQueue(invocation.queue)) {
                        result = this.routeToQueue(
                            nextInvocation,
                            nextInvocation.queueMetadata?.originQueue ??
                                invocation.queueMetadata?.originQueue ??
                                'hogflow',
                            nextInvocation.queueMetadata?.originPriority ??
                                invocation.queueMetadata?.originPriority ??
                                invocation.queuePriority
                        )
                    } else {
                        result = await this.executeFetch(nextInvocation, options)
                    }
                } else if (queueParamsType === 'sendPushNotification') {
                    result = await this.deps.pushNotificationService.executeSendPushNotification(
                        nextInvocation,
                        options?.isTest ?? false
                    )
                    if (isEmailQueue(invocation.queue) && !result.finished) {
                        this.keepPushRetryInEmailQueueOrder(result, invocation)
                    }
                } else if (queueParamsType === 'email') {
                    const routeToEmailQueue = !isEmailQueue(invocation.queue) && !options?.isTest
                    if (routeToEmailQueue) {
                        result = this.routeEmailToQueue(nextInvocation, invocation.queuePriority)
                    } else {
                        if (isEmailQueue(invocation.queue)) {
                            nextInvocation.queueMetadata = invocation.queueMetadata
                            nextInvocation.queuePriority = getEmailQueuePriority(nextInvocation.hogFunction.metadata)
                        }
                        result = await this.deps.emailService.executeSendEmail(nextInvocation, options?.isTest ?? false)
                    }
                } else {
                    throw new Error(`Unknown queue type: ${queueParamsType}`)
                }
            } else {
                const { metrics: _m, logs: _l, ...previousResultWithoutMetrics } = result || {}
                result = await this.execute(
                    nextInvocation,
                    options,
                    previousResultWithoutMetrics,
                    consumeInlineAsyncBudget
                )
            }

            logs.push(...result.logs)
            metrics.push(...result.metrics)

            if (result.finished || result.invocation.queueScheduledAt || result.invocation.queue !== invocation.queue) {
                break
            }
        }

        if (result.finished) {
            const capturedAt = invocation.state.globals.event?.captured_at
            if (capturedAt) {
                const e2eLagMs = Date.now() - new Date(capturedAt).getTime()
                destinationE2eLagMsSummary.observe(e2eLagMs)
            }
        }

        result.logs = logs
        result.metrics = metrics

        return result
    }

    async execute(
        invocation: CyclotronJobInvocationHogFunction,
        options: HogExecutorExecuteOptions = {},
        previousResult: HogExecutorPreviousResult = {},
        consumeInlineAsyncBudget: () => void = () => {}
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        return this.hogExecutor.execute(
            invocation,
            {
                ...options,
                asyncFunctionsNames: options.asyncFunctionsNames ?? getRegisteredAsyncFunctionNames(),
                functions: {
                    generateMessagingPreferencesUrl: (identifier): string | null => {
                        return identifier && typeof identifier === 'string'
                            ? this.deps.recipientTokensService.generatePreferencesUrl(
                                  { team_id: invocation.teamId, identifier },
                                  preferencesTokenSourceForInvocation(invocation)
                              )
                            : null
                    },
                    ...options.functions,
                },
                onAsyncFunction: async ({ name, args, globals }, result) => {
                    const handler = getAsyncFunctionHandler(name)
                    if (!handler) {
                        throw new Error(`Unknown async function '${name}'`)
                    }
                    await handler.execute(
                        args,
                        {
                            invocation: result.invocation,
                            globals,
                            teamManager: this.deps.teamManager,
                            siteUrl: this.config.siteUrl,
                            internalApiBaseUrl: this.config.internalApiBaseUrl,
                            conversationsTicketsJwt: this.deps.conversationsTicketsJwt,
                            customerAnalyticsAccountsJwt: this.deps.customerAnalyticsAccountsJwt,
                            consumeInlineAsyncBudget,
                        },
                        result
                    )
                },
            },
            previousResult
        )
    }

    private routeEmailToQueue(
        invocation: CyclotronJobInvocationHogFunction,
        originPriority: number
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> {
        const priorityClass = getEmailQueuePriorityClass(invocation.hogFunction.metadata)
        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(
            invocation,
            {
                queue: 'email',
                queuePriority: EMAIL_QUEUE_PRIORITY[priorityClass],
                queueParameters: invocation.queueParameters,
                queueMetadata: {
                    ...invocation.queueMetadata,
                    originQueue: invocation.queue,
                    originPriority,
                },
            },
            { finished: false }
        )

        result.metrics.push({
            team_id: invocation.teamId,
            app_source_id: invocation.parentRunId ?? invocation.functionId,
            instance_id: invocation.state.actionId || invocation.id,
            metric_kind: 'email',
            metric_name: 'email_queued',
            count: 1,
        })

        cdpEmailQueuedTotal.labels(priorityClass).inc()

        return result
    }

    private keepPushRetryInEmailQueueOrder(
        result: CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>,
        entryInvocation: CyclotronJobInvocationHogFunction
    ): void {
        const { originQueue, originPriority } = entryInvocation.queueMetadata ?? {}
        result.invocation.queueMetadata = { ...result.invocation.queueMetadata, originQueue, originPriority }
        result.invocation.queuePriority = getEmailQueuePriority(result.invocation.hogFunction.metadata)
    }

    private routeToQueue(
        invocation: CyclotronJobInvocationHogFunction,
        targetQueue: string,
        originPriority: number
    ): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> {
        return createInvocationResult<CyclotronJobInvocationHogFunction>(
            invocation,
            {
                queue: targetQueue as CyclotronJobInvocationHogFunction['queue'],
                queuePriority: originPriority,
                queueParameters: invocation.queueParameters,
                queueMetadata: undefined,
            },
            { finished: false }
        )
    }

    private async loadIntegrationTokenReplacements(hogFunction: HogFunctionType): Promise<[string, string][]> {
        const integrationInputs = await this.deps.hogInputsService.loadIntegrationInputs(hogFunction)
        return Object.values(integrationInputs).flatMap(({ value }): [string, string][] => {
            if (Array.isArray(value) || !value?.access_token_raw) {
                return []
            }
            return this.deps.hogInputsService
                .acceptedAccessTokenPlaceholders(value.$integration_id)
                .map((placeholder) => [placeholder, value.access_token_raw])
        })
    }

    @instrumented('hog-executor.executeFetch')
    async executeFetch(
        invocation: CyclotronJobInvocationHogFunction,
        options?: Pick<HogExecutorExecuteAsyncOptions, 'maxFetchRetries'>
    ): Promise<CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction>> {
        const templateId = invocation.hogFunction.template_id ?? 'unknown'
        if (invocation.queueParameters?.type !== 'fetch') {
            throw new Error('Bad invocation')
        }

        const params = invocation.queueParameters

        const result = createInvocationResult<CyclotronJobInvocationHogFunction>(
            invocation,
            {},
            {
                finished: false,
            }
        )
        const addLog = createAddLogFunction(result.logs)

        const method = params.method.toUpperCase()
        let headers = params.headers ?? {}

        if (params.url.startsWith('https://googleads.googleapis.com/') && !headers['developer-token']) {
            headers['developer-token'] = this.config.googleAdwordsDeveloperToken
        }

        const tokenReplacements = await this.loadIntegrationTokenReplacements(invocation.hogFunction)
        const replaceTokens = (value: string): string =>
            tokenReplacements.reduce((acc, [placeholder, token]) => acc.replaceAll(placeholder, token), value)

        params.body = params.body ? replaceTokens(params.body) : params.body
        headers = Object.fromEntries(Object.entries(headers).map(([key, value]) => [key, replaceTokens(value)]))
        params.url = replaceTokens(params.url)

        const failSigning = (error: string): CyclotronJobInvocationResult<CyclotronJobInvocationHogFunction> => {
            addLog('error', error)
            result.error = new Error(error)
            result.finished = true
            return result
        }

        let signedHeaders = headers

        if (params.secret_headers_input) {
            const resolved = resolveSecretHeaders(params.secret_headers_input, invocation.hogFunction)
            if (!resolved.ok) {
                return failSigning(resolved.error)
            }
            signedHeaders = overrideHeaders(signedHeaders, resolved.headers)
        }

        if (isPostHogIngestUrl(params.url)) {
            try {
                const team = await this.deps.teamManager.getTeam(invocation.teamId)
                if (
                    team &&
                    isSelfReferentialIngestFetch({
                        url: params.url,
                        body: params.body,
                        headers: signedHeaders,
                        team,
                    })
                ) {
                    const functionId = invocation.hogFunction.id
                    const depth = getSelfLoopDepth(invocation.state.globals.event?.properties, functionId)

                    if (depth >= SELF_LOOP_MAX_DEPTH) {
                        selfLoopGuardCounter.inc({ mode: 'enforce', action: 'blocked' })
                        addLog(
                            'error',
                            `Refusing to fetch a PostHog ingestion endpoint using this project's own API key - this destination's event-forwarding loop has already repeated ${SELF_LOOP_MAX_DEPTH} times. To capture an event back into this project use the 'postHogCapture' helper, or to enrich incoming events use a transformation.`
                        )
                        result.error = new Error('Self-referential event-forwarding loop blocked at max depth')
                        result.finished = true
                        return result
                    }
                    if (!canCarrySelfLoopDepth(params.url, params.body)) {
                        selfLoopGuardCounter.inc({ mode: 'enforce', action: 'blocked_uncountable' })
                        addLog(
                            'error',
                            `Refusing to fetch a PostHog ingestion endpoint using this project's own API key, because the request body is not a batch of JSON event objects and this destination's event-forwarding loop cannot be counted. Send every event in 'batch' as a JSON object, or use the 'postHogCapture' helper to capture an event back into this project.`
                        )
                        result.error = new Error(
                            'Self-referential ingest fetch blocked because its loop cannot be counted'
                        )
                        result.finished = true
                        return result
                    }
                    selfLoopGuardCounter.inc({ mode: 'enforce', action: 'allowed_with_counter' })
                    params.body = injectSelfLoopDepth(params.body, functionId, depth + 1)
                }
            } catch (err) {
                logger.warn('🦔', '[HogExecutor] Self-loop guard skipped due to an internal error', {
                    error: err,
                    teamId: invocation.teamId,
                })
            }
        }

        const sentBody = ['GET', 'HEAD'].includes(method) ? '' : (params.body ?? '')

        if (params.standard_webhooks) {
            const resolved = resolveStandardWebhooksKey(params.standard_webhooks, invocation.hogFunction)
            if (!resolved.ok) {
                return failSigning(resolved.error)
            }
            signedHeaders = signStandardWebhooksRequest({
                webhookId: params.standard_webhooks.webhook_id,
                body: sentBody,
                headers: signedHeaders,
                key: resolved.key,
            })
        }

        if (params.hmac_sha256) {
            if (!sentBody) {
                return failSigning(
                    'HMAC-SHA256 signing failed: this format signs only the request body, and this request sends none, so every request would carry the same signature. Send a body with POST or PUT, or use Standard Webhooks, which also signs a delivery id and a timestamp.'
                )
            }
            const resolved = resolveHmacSha256Secret(params.hmac_sha256, invocation.hogFunction)
            if (!resolved.ok) {
                return failSigning(resolved.error)
            }
            signedHeaders = signHmacSha256Request({
                webhookId: params.hmac_sha256.webhook_id,
                body: sentBody,
                headers: signedHeaders,
                secret: resolved.secret,
            })
        }

        if (params.aws_sigv4) {
            const resolved = resolveAwsSigV4Credentials(params.aws_sigv4, invocation.hogFunction)
            if (!resolved.ok) {
                return failSigning(resolved.error)
            }
            signedHeaders = signAwsRequest({
                method,
                url: params.url,
                body: sentBody,
                headers: signedHeaders,
                credentials: resolved.credentials,
            })
        }

        const fetchParams: FetchOptions = { method, headers: signedHeaders }

        if (sentBody) {
            fetchParams.body = sentBody
        }

        const { fetchError, fetchResponse, fetchDuration } = await cdpTrackedFetch({
            url: params.url,
            fetchParams,
            templateId,
            teamId: invocation.teamId,
            hogFunctionId: invocation.hogFunction.id,
        })

        result.invocation.state.timings.push({
            kind: 'async_function',
            duration_ms: fetchDuration,
        })

        result.invocation.state.attempts++

        if (!fetchResponse || (fetchResponse?.status && fetchResponse.status >= 400)) {
            const nonFailureSchemaEntry = invocation.hogFunction.inputs_schema?.find(
                (s) => s.type === 'non_failure_status_codes'
            )
            const nonFailureConfig = nonFailureSchemaEntry
                ? (invocation.hogFunction.inputs?.[nonFailureSchemaEntry.key]?.value as
                      | Array<number | string>
                      | null
                      | undefined)
                : undefined
            const isNonFailure = isNonFailureStatus(fetchResponse?.status, nonFailureConfig)

            const canRetry = isFetchResponseRetriable(fetchResponse, fetchError)
            const maxRetries = options?.maxFetchRetries ?? this.config.fetchRetries
            const willRetry = canRetry && result.invocation.state.attempts < maxRetries

            let message = `HTTP fetch failed on attempt ${result.invocation.state.attempts} with status code ${
                fetchResponse?.status ?? '(none)'
            }.`

            if (fetchError) {
                message += ` Error: ${fetchErrorDetail(fetchError)}.`
            }

            if (willRetry) {
                message += ` Retrying.`
            }

            addLog(isNonFailure ? 'info' : 'error', message)

            if (willRetry) {
                await fetchResponse?.dump()
                result.invocation.queueParameters = params
                result.invocation.queuePriority = invocation.queuePriority + 1
                result.invocation.queueScheduledAt = getNextRetryTime(
                    this.config.fetchBackoffBaseMs,
                    this.config.fetchBackoffMaxMs,
                    result.invocation.state.attempts,
                    parseRetryAfterMs(fetchResponse)
                )

                return result
            } else if (!isNonFailure) {
                result.error = new Error(message)
            }
        }

        result.invocation.state.attempts = 0

        let body: unknown = undefined
        try {
            body = await fetchResponse?.text()

            if (typeof body === 'string') {
                try {
                    body = parseJSON(body)
                } catch {}
            }
        } catch (e) {
            addLog(
                'error',
                e.name === 'ResponseTooLargeError'
                    ? `The response body is larger than ${MAX_FETCH_RESPONSE_BYTES / 1024 / 1024} MB, so it was not read.`
                    : `Failed to parse response body: ${e.message}`
            )
            body = undefined
        }

        const hogVmResponse: {
            status: number
            body: unknown
        } = {
            status: fetchResponse?.status ?? 500,
            body: body ?? (fetchError ? `${fetchError.name}: ${fetchErrorDetail(fetchError)}` : undefined),
        }

        result.invocation.state.vmState!.stack.push(hogVmResponse)
        result.execResult = hogVmResponse

        result.metrics.push({
            team_id: invocation.teamId,
            app_source_id: invocation.parentRunId ?? invocation.functionId,
            metric_kind: 'other',
            metric_name: 'fetch',
            count: 1,
        })

        return result
    }
}
