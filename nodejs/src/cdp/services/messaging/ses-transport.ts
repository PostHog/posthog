import { SESv2Client, SESv2ClientConfig, SendEmailCommand, SendEmailCommandInput } from '@aws-sdk/client-sesv2'
import { NodeHttpHandler } from '@smithy/node-http-handler'
import { AsyncLocalStorage } from 'node:async_hooks'
import { AgentOptions, Agent as HttpAgent } from 'node:http'
import { Agent as HttpsAgent } from 'node:https'
import { Socket } from 'node:net'
import { Duplex } from 'node:stream'
import { Counter, Histogram } from 'prom-client'

import { LoadedAttachment, settleBeforeAbortEvenWhileCredentialsStall } from './attachment-store'

export type { MessageHeader } from '@aws-sdk/client-sesv2'

export type SesEmail = SendEmailCommandInput

export type SesClientOptions = Pick<SESv2ClientConfig, 'region' | 'endpoint' | 'credentials' | 'retryStrategy'>

export type SesClientMode = 'one_attempt' | 'pooled'

export type SesSend =
    | { email: SesEmail; mode: SesClientMode; deadline?: AbortSignal }
    | { email: SesEmail; files: LoadedAttachment[]; deadline: AbortSignal; mode?: 'one_attempt' }

export const sesClientMode = (send: SesSend): SesClientMode => ('files' in send ? 'one_attempt' : send.mode)

const SES_THROTTLE_ERROR_NAMES = ['TooManyRequestsException', 'ThrottlingException'] as const
export type SesThrottleErrorName = (typeof SES_THROTTLE_ERROR_NAMES)[number]

const SES_REFUSAL_NAMES = [
    'MessageRejected',
    'MailFromDomainNotVerifiedException',
    'AccountSuspendedException',
    'SendingPausedException',
    'LimitExceededException',
    'NotFoundException',
    'BadRequestException',
] as const

export type SesSendOutcome =
    | { kind: 'accepted'; messageId: string }
    | { kind: 'not_sent'; reason: 'throttled'; errorName: SesThrottleErrorName; message: string }
    | { kind: 'not_sent'; reason: 'before_deadline'; cause: unknown }
    | { kind: 'not_sent'; reason: 'never_reached_ses'; message: string }
    | { kind: 'refused'; errorName: string; message: string; requestId?: string }
    | { kind: 'unknown'; message: string; requestId?: string }

export type SesSendOutcomeKind = SesSendOutcome['kind']

export type SesSendOutcomeOf<K extends SesSendOutcomeKind> = Extract<SesSendOutcome, { kind: K }>

type SendKind = 'plain' | 'files'

const WITH_FILES_LABEL = { plain: 'false', files: 'true' } satisfies Record<SendKind, 'true' | 'false'>

const failuresBeforeTheRequestLeft = new WeakSet<object>()

type ConnectionOfASend = { state: 'none' | 'opening' | 'ready' }

const connectionOfTheSend = new AsyncLocalStorage<ConnectionOfASend>()

const isObject = (value: unknown): value is object => typeof value === 'object' && value !== null

const TCP_KEEPALIVE_INITIAL_DELAY_MS = 1000

const probesASilentPeer = (socket: Duplex): socket is Duplex & Pick<Socket, 'setKeepAlive'> =>
    'setKeepAlive' in socket && typeof socket.setKeepAlive === 'function'

const markFailuresUntil =
    (readyEvent: 'connect' | 'secureConnect') =>
    (socket: Duplex | null | undefined): Duplex | null | undefined => {
        if (socket && probesASilentPeer(socket)) {
            socket.setKeepAlive(true, TCP_KEEPALIVE_INITIAL_DELAY_MS)
        }
        let ready = false
        const connection = connectionOfTheSend.getStore()
        if (socket && connection) {
            connection.state = 'opening'
        }
        socket?.once(readyEvent, () => {
            ready = true
            if (connection) {
                connection.state = 'ready'
            }
        })
        socket?.prependListener('error', (error: unknown) => {
            if (!ready && isObject(error)) {
                failuresBeforeTheRequestLeft.add(error)
            }
        })
        return socket
    }

const ONE_REQUEST_PER_CONNECTION: AgentOptions = { keepAlive: false, maxSockets: Infinity }

const SDK_DEFAULT_POOL: AgentOptions = { keepAlive: true, maxSockets: 50 }

class HttpAgentThatMarksEarlyFailures extends HttpAgent {
    override createConnection(...args: Parameters<HttpAgent['createConnection']>): Duplex | null | undefined {
        return markFailuresUntil('connect')(super.createConnection(...args))
    }
}

class HttpsAgentThatMarksEarlyFailures extends HttpsAgent {
    override createConnection(...args: Parameters<HttpsAgent['createConnection']>): Duplex | null | undefined {
        return markFailuresUntil('secureConnect')(super.createConnection(...args))
    }
}

const withConnectionsOf = (client: SESv2Client, agent: AgentOptions): SESv2Client => {
    const handler = client.config.requestHandler
    if (!(handler instanceof NodeHttpHandler)) {
        throw new Error('The SES client did not build a Node HTTP handler')
    }
    handler.updateHttpClientConfig('httpAgent', new HttpAgentThatMarksEarlyFailures(agent))
    handler.updateHttpClientConfig('httpsAgent', new HttpsAgentThatMarksEarlyFailures(agent))
    return client
}

const SDK_CONNECTION_TIMEOUT_MESSAGE = 'did not establish a connection with the server'

type FailedSend = Exclude<SesSendOutcome, { kind: 'accepted' }>

type NotSentReason = SesSendOutcomeOf<'not_sent'>['reason']

const SES_DID_NOT_CONFIRM_BEFORE_THE_DEADLINE =
    'SES did not answer before the send deadline. It may have sent the email, so it is not sent again.'

const AFTER_AN_ATTEMPT_THAT_MAY_HAVE_SENT = {
    throttled: 'SES throttled a retry after an earlier attempt that may have sent the email, so it is not sent again.',
    before_deadline:
        'SES did not answer a retry before the send deadline, after an earlier attempt that may have sent the email, so it is not sent again.',
    never_reached_ses:
        'A retry never reached SES, after an earlier attempt that may have sent the email, so it is not sent again.',
} satisfies Record<NotSentReason, string>

const sesThrottleResponsesTotal = new Counter({
    name: 'cdp_ses_throttle_responses_total',
    help: 'SES API responses classified as throttle/rate-limit. Sustained nonzero rate means the local bucket is set too high vs. the SES quota.',
    labelNames: ['error_code'],
})

const sesSendResultsTotal = new Counter({
    name: 'cdp_ses_send_results_total',
    help: 'SES SendEmail calls by result: success, throttled (rescheduled, with the error code in cdp_ses_throttle_responses_total), never_reached_ses (rescheduled, because the call failed before its request left the worker), before_deadline (a send with a deadline rescheduled because the deadline passed before its request reached SES), may_have_sent (failed without a resend, because its request may have reached SES), or the error name SES refused it with (a known name, or other).',
    labelNames: ['result'],
})

const sesSendDurationMs = new Histogram({
    name: 'cdp_ses_send_duration_ms',
    help: 'Duration of the SES SendEmail call in milliseconds, by whether SES accepted the email (success or error), whether it carried attachment files (with_files), and the SES client mode (one_attempt or pooled).',
    labelNames: ['result', 'with_files', 'mode'],
    buckets: [25, 50, 100, 250, 500, 1_000, 2_500, 5_000, 10_000, 30_000],
})

const errorNameOf = (error: unknown): string | undefined => (error instanceof Error ? error.name : undefined)

const messageOf = (error: unknown): string => (error instanceof Error ? error.message : String(error))

const isTheSdkConnectionTimeout = (error: unknown): boolean =>
    errorNameOf(error) === 'TimeoutError' && messageOf(error).includes(SDK_CONNECTION_TIMEOUT_MESSAGE)

const isOneOf = <T extends string>(names: readonly T[], name: string | undefined): name is T =>
    (names as readonly (string | undefined)[]).includes(name)

const connectionTriesOf = (error: unknown): unknown[] => {
    const tries = (error as { errors?: unknown } | null | undefined)?.errors
    return Array.isArray(tries) && tries.length > 0 ? tries : [error]
}

const FIRST_STEP_AFTER_SIGNING = 'deserialize'

const BENEATH_THE_DESERIALIZER = 'low'

const sesRefusalStatusOf = (response: unknown): number | undefined => {
    const statusCode = (response as { statusCode?: number } | undefined)?.statusCode
    return statusCode !== undefined && statusCode >= 400 && statusCode < 500 ? statusCode : undefined
}

const SES_THROTTLE_STATUS = 429

type Attempt =
    | { reached: 'not_started' }
    | { reached: 'never_left_the_worker'; why: string }
    | { reached: 'ses_refused_it'; status: number }
    | { reached: 'may_have_reached_ses' }

type Attempts = { last: Attempt; anEarlierMayHaveReachedSes: boolean }

function watchTheAttempts(command: SendEmailCommand): () => Attempts {
    let attempt: Attempt = { reached: 'not_started' }
    let anEarlierMayHaveReachedSes = false
    command.middlewareStack.add(
        (next) => async (args) => {
            anEarlierMayHaveReachedSes ||= attempt.reached === 'may_have_reached_ses'
            attempt = { reached: 'may_have_reached_ses' }
            try {
                const httpAnswer = await next(args)
                const status = sesRefusalStatusOf(httpAnswer.response)
                if (status !== undefined) {
                    attempt = { reached: 'ses_refused_it', status }
                }
                return httpAnswer
            } catch (error) {
                if (isObject(error) && (failuresBeforeTheRequestLeft.has(error) || isTheSdkConnectionTimeout(error))) {
                    attempt = {
                        reached: 'never_left_the_worker',
                        why: connectionTriesOf(error).map(messageOf).join('; '),
                    }
                }
                throw error
            }
        },
        { step: FIRST_STEP_AFTER_SIGNING, priority: BENEATH_THE_DESERIALIZER, name: 'watchTheAttempts' }
    )
    return () => ({ last: attempt, anEarlierMayHaveReachedSes })
}

function withSesRequestId(failure: FailedSend, error: unknown): FailedSend {
    const requestId = (error as { $metadata?: { requestId?: string } } | null | undefined)?.$metadata?.requestId
    return requestId && (failure.kind === 'refused' || failure.kind === 'unknown') ? { ...failure, requestId } : failure
}

function failedSend(failure: FailedSend, anEarlierMayHaveReachedSes: boolean): FailedSend {
    return failure.kind === 'not_sent' && anEarlierMayHaveReachedSes
        ? { kind: 'unknown', message: AFTER_AN_ATTEMPT_THAT_MAY_HAVE_SENT[failure.reason] }
        : failure
}

function failedAttempt(
    attempt: Attempt,
    error: unknown,
    deadline: AbortSignal | undefined,
    stillConnecting: boolean
): FailedSend {
    switch (attempt.reached) {
        case 'never_left_the_worker':
            return { kind: 'not_sent', reason: 'never_reached_ses', message: attempt.why }
        case 'not_started':
            return deadline?.aborted
                ? { kind: 'not_sent', reason: 'before_deadline', cause: error }
                : { kind: 'not_sent', reason: 'never_reached_ses', message: messageOf(error) }
        case 'ses_refused_it': {
            const name = errorNameOf(error) ?? 'Error'
            if (isOneOf(SES_THROTTLE_ERROR_NAMES, name)) {
                return { kind: 'not_sent', reason: 'throttled', errorName: name, message: messageOf(error) }
            }
            if (attempt.status === SES_THROTTLE_STATUS) {
                return {
                    kind: 'not_sent',
                    reason: 'throttled',
                    errorName: 'TooManyRequestsException',
                    message: messageOf(error),
                }
            }
            return deadline?.aborted
                ? { kind: 'not_sent', reason: 'before_deadline', cause: error }
                : { kind: 'refused', errorName: name, message: messageOf(error) }
        }
        case 'may_have_reached_ses':
            if (deadline?.aborted && stillConnecting) {
                return { kind: 'not_sent', reason: 'before_deadline', cause: error }
            }
            return {
                kind: 'unknown',
                message: deadline?.aborted ? SES_DID_NOT_CONFIRM_BEFORE_THE_DEADLINE : messageOf(error),
            }
    }
}

function resultLabelOf(failure: FailedSend): string {
    switch (failure.kind) {
        case 'not_sent':
            return failure.reason
        case 'refused':
            return isOneOf(SES_REFUSAL_NAMES, failure.errorName) ? failure.errorName : 'other'
        case 'unknown':
            return 'may_have_sent'
    }
}

function withAttachments(email: SesEmail, files: LoadedAttachment[]): SesEmail {
    if (!email.Content?.Simple || files.length === 0) {
        return email
    }
    const Attachments = files.map(({ file, bytes }) => ({
        RawContent: bytes,
        FileName: file.filename,
        ContentType: file.contentType,
        ContentId: file.contentId,
        ContentDisposition: file.contentId ? ('INLINE' as const) : ('ATTACHMENT' as const),
        ContentTransferEncoding: 'BASE64' as const,
    }))
    return { ...email, Content: { ...email.Content, Simple: { ...email.Content.Simple, Attachments } } }
}

export class SesTransport {
    private readonly oneAttempt: SESv2Client
    private readonly pooled: SESv2Client

    constructor(options: SesClientOptions) {
        const { region, endpoint, credentials } = options
        this.oneAttempt = withConnectionsOf(
            new SESv2Client({ region, endpoint, credentials, maxAttempts: 1 }),
            ONE_REQUEST_PER_CONNECTION
        )
        this.pooled = withConnectionsOf(new SESv2Client(options), SDK_DEFAULT_POOL)
    }

    async send(send: SesSend): Promise<SesSendOutcome> {
        const kind: SendKind = 'files' in send ? 'files' : 'plain'
        const deadline = 'deadline' in send ? send.deadline : undefined
        const mode = sesClientMode(send)
        const client = mode === 'one_attempt' ? this.oneAttempt : this.pooled
        const command = new SendEmailCommand('files' in send ? withAttachments(send.email, send.files) : send.email)
        const attempts = watchTheAttempts(command)
        const connection: ConnectionOfASend = { state: 'none' }
        const startedAt = performance.now()
        const observeDuration = (result: 'success' | 'error'): void =>
            sesSendDurationMs
                .labels({ result, with_files: WITH_FILES_LABEL[kind], mode })
                .observe(performance.now() - startedAt)
        try {
            const response = await connectionOfTheSend.run(connection, () =>
                deadline
                    ? settleBeforeAbortEvenWhileCredentialsStall(
                          deadline,
                          client.send(command, { abortSignal: deadline })
                      )
                    : client.send(command)
            )
            if (!response.MessageId) {
                throw Object.assign(new Error('No messageId returned from SES'), { $metadata: response.$metadata })
            }
            observeDuration('success')
            sesSendResultsTotal.inc({ result: 'success' })
            return { kind: 'accepted', messageId: response.MessageId }
        } catch (error: unknown) {
            observeDuration('error')
            const { last, anEarlierMayHaveReachedSes } = attempts()
            const plainOneAttemptStillConnecting =
                kind === 'plain' && mode === 'one_attempt' && connection.state === 'opening'
            const lastAttempt = failedAttempt(last, error, deadline, plainOneAttemptStillConnecting)
            if (lastAttempt.kind === 'not_sent' && lastAttempt.reason === 'throttled') {
                sesThrottleResponsesTotal.inc({ error_code: lastAttempt.errorName })
            }
            const failure = withSesRequestId(failedSend(lastAttempt, anEarlierMayHaveReachedSes), error)
            sesSendResultsTotal.inc({ result: resultLabelOf(failure) })
            return failure
        }
    }

    destroy(): void {
        this.oneAttempt.destroy()
        this.pooled.destroy()
    }
}
