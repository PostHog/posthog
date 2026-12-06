import http from 'http'
import { AddressInfo } from 'net'
import { text } from 'stream/consumers'
import { setTimeout as sleep } from 'timers/promises'

import { EmailTrackingCodeSigner } from '~/cdp/services/messaging/helpers/tracking-code'
import { parseJSON } from '~/common/utils/json-parse'

import { durationMs } from '../duration'
import { createCertificates } from './certificates'
import { CardFault, FaultList, FaultRule, SesAnswer, SesStatusAnswer, hitOf, isReadAnswer, ruleOf } from './faults'
import {
    FeedbackEvent,
    FeedbackPlan,
    FeedbackShares,
    SIGNING_CERT_PATH,
    SnsSigner,
    notificationOf,
    postFeedback,
} from './feedback'
import { NO_PG_FAULTS, PgProxy, startPgProxy } from './postgres'
import { problemsOf } from './problems'
import { Proxy, serveConnect } from './proxy'
import {
    ConfigurationSets,
    SEND_EMAIL_PATH,
    SesMessage,
    addressesOf,
    readSendEmail,
    trackingCodeOf,
    unitIdOf,
} from './ses'
import { TRUTH_PAGE_LIMIT, Truth, truthMessageOf } from './truth'

export type { CardFault, FaultRule } from './faults'
export { FeedbackShares } from './feedback'
export {
    AmbiguousParams,
    ReadPoolExhaustedParams,
    ReadThrottleParams,
    SesRejectParams,
    SesThrottleParams,
} from './faults'
export type { SesAttachment, SesMessage } from './ses'
export { UNIT_EMAIL_DOMAIN } from './ses'
export type { TruthAttachment, TruthHead, TruthMessage, TruthPage, TruthRecord } from './truth'

export const WEBHOOK_HOST = 'hooks.example.com'

const FAULT_OBSERVED_WITHIN_MS = 10_000
const FAULT_POLL_MS = 100

export type FaultHold = {
    observed(holdEnds?: AbortSignal): Promise<boolean>
    accepted?(until: AbortSignal): Promise<boolean>
    hits?(): Promise<string[]>
    release(): Promise<void>
}

type HeldFault = {
    firstAppliedAt(): Promise<number | undefined>
    hits?(): Promise<string[]>
    remove(): Promise<void>
}

async function appliedBefore(
    fault: HeldFault,
    windowEnds: AbortSignal | undefined,
    deadline: number
): Promise<boolean> {
    let windowEndsAt = deadline
    const endWindow = (): void => {
        windowEndsAt = Math.min(windowEndsAt, Date.now())
    }
    if (windowEnds?.aborted) {
        endWindow()
    }
    windowEnds?.addEventListener('abort', endWindow, { once: true })
    const appliedInWindow = async (): Promise<boolean> => {
        const appliedAt = await fault.firstAppliedAt()
        return appliedAt !== undefined && appliedAt <= windowEndsAt
    }
    try {
        let readFrom = Date.now()
        let applied = await appliedInWindow()
        while (!applied && !windowEnds?.aborted && Date.now() <= deadline) {
            await sleep(FAULT_POLL_MS, undefined, { signal: windowEnds }).catch(() => undefined)
            readFrom = Date.now()
            applied = await appliedInWindow()
        }
        // A read that started before the window ended can answer after it, so its negative answer gets one more read.
        return applied || (readFrom <= windowEndsAt && (await appliedInWindow()))
    } finally {
        windowEnds?.removeEventListener('abort', endWindow)
    }
}

// A read fault meets reads that a role makes on its own schedule, so it counts as observed anywhere in its hold.
export const observedWithinMsOf = (rule: FaultRule): number =>
    isReadAnswer(rule.answer) ? (rule.for === undefined ? Infinity : durationMs(rule.for)) : FAULT_OBSERVED_WITHIN_MS

export function holdOf(fault: HeldFault, observedWithinMs = FAULT_OBSERVED_WITHIN_MS): FaultHold {
    const released = new AbortController()
    return {
        observed: async (holdEnds) => {
            const ends = holdEnds ? AbortSignal.any([holdEnds, released.signal]) : released.signal
            return !ends.aborted && (await appliedBefore(fault, ends, Date.now() + observedWithinMs))
        },
        accepted: (until) => appliedBefore(fault, until, Infinity),
        hits: () => fault.hits?.() ?? Promise.resolve([]),
        release: () => {
            released.abort()
            return fault.remove()
        },
    }
}

export type ProviderEdgeOptions = {
    port: number
    configurationSets?: ConfigurationSets
    trackingKeys?: string
    caDir?: string
    region?: string
    feedbackUrl?: string
    truth?: Truth
}

export type ProviderEdge = {
    url: string
    caCertPath?: string
    pgProxyOf(upstream: string): Promise<string>
    pgReaderOf(upstream: string): Promise<string>
    pgReadBytes(): Promise<{ at: number; bytes: number }>
    sent: readonly SesMessage[]
    addFault(rule: FaultRule): string
    firstAppliedAt(faultId: string): number | undefined
    hitsOf(faultId: string): string[]
    removeFault(faultId: string): void
    hold(rule: FaultRule): FaultHold
    clearFaults(): void
    setConfigurationSets(configurationSets: ConfigurationSets): void
    close(): Promise<void>
}

type Reply = { status: number; body?: object; errorType?: string }

type Silence = 'drop-connection' | 'no-answer' | 'stalled-body'

type Held = { heldBy: string; reply: Reply }

const silenceOf = ({ kind }: SesAnswer): Silence | undefined =>
    kind === 'drop-connection' || kind === 'no-answer' || kind === 'stalled-body' ? kind : undefined

function respond(res: http.ServerResponse, { status, body, errorType }: Reply): void {
    res.writeHead(status, {
        'content-type': 'application/json',
        ...(errorType ? { 'x-amzn-errortype': errorType } : {}),
    })
    res.end(body === undefined ? undefined : JSON.stringify(body))
}

function sesError(answer: SesStatusAnswer): Reply {
    return { status: answer.status, body: { message: answer.message }, errorType: answer.type }
}

function parseBody(raw: string): unknown {
    try {
        return parseJSON(raw || '{}')
    } catch {
        return undefined
    }
}

const LONGEST_TIMER_MS = 2 ** 31 - 1

export const headWaitOf = (waitMs: string | null): number => Math.min(integerAtLeast(waitMs, 0, 0), LONGEST_TIMER_MS)

function integerAtLeast(value: string | null, min: number, fallback: number): number {
    const parsed = Number(value ?? fallback)
    return Number.isInteger(parsed) && parsed >= min ? parsed : fallback
}

type Feedback = { signer: SnsSigner; url: string }

export async function startProviderEdge(options: ProviderEdgeOptions): Promise<ProviderEdge> {
    const truth = options.truth ?? new Truth()
    let configurationSets = options.configurationSets
    const sent: SesMessage[] = []
    const faults = new FaultList()
    const trackingSigner = options.trackingKeys ? new EmailTrackingCodeSigner(options.trackingKeys, '') : undefined

    const trackedOf = (
        trackingCode: string | undefined
    ): { actionId?: string; flowId?: string; invocationId?: string } => {
        const tracked = trackingCode === undefined ? undefined : trackingSigner?.parse(trackingCode)
        return { actionId: tracked?.actionId, flowId: tracked?.functionId, invocationId: tracked?.invocationId }
    }

    const sendEmail = (body: unknown): Reply | Silence | Held => {
        const request = readSendEmail(body, configurationSets)
        if ('error' in request) {
            truth.append({ kind: 'ses.send', status: request.error.status, detail: { error: request.error.message } })
            return sesError(request.error)
        }
        const { message } = request
        const recipients = addressesOf(message.to)
        const correlation = { unitId: unitIdOf(recipients), ...trackedOf(trackingCodeOf(message)) }
        const addresses = addressesOf([...message.to, ...(message.cc ?? []), ...(message.bcc ?? [])])
        const fault = faults.takeSes(addresses, hitOf(correlation.unitId, [...addresses].sort().join(',')))
        if (fault?.answer.kind === 'ambiguous' && !fault.answer.accepted) {
            truth.append({ kind: 'ses.send', status: 0, fault: fault.name, ...correlation, detail: {} })
            return 'drop-connection'
        }
        const silence = fault && silenceOf(fault.answer)
        if (silence) {
            truth.append({ kind: 'ses.send', status: 0, fault: fault.name, ...correlation, detail: {} })
            return silence
        }
        if (fault?.answer.kind === 'status') {
            const { answer } = fault.answer
            truth.append({
                kind: 'ses.send',
                status: answer.status,
                fault: fault.name,
                ...correlation,
                detail: { errorType: answer.type },
            })
            return sesError(answer)
        }
        const messageId = `provider-edge-${truth.records.length + 1}`
        const accepted: SesMessage = { messageId, ...message }
        sent.push(accepted)
        truth.append({
            kind: 'ses.send',
            status: 200,
            fault: fault?.name,
            ...correlation,
            detail: { message: truthMessageOf(accepted) },
        })
        if (fault?.answer.kind === 'bounce' && feedback) {
            postInBackground(() => sendFeedback(feedback, accepted, ['hardBounce'], correlation.unitId, fault.name))
        } else if (plan && feedback && accepted.configurationSet !== undefined) {
            const events = plan.eventsOfNextSend(accepted.tracked !== false)
            if (events.length > 0) {
                postInBackground(() => sendFeedback(feedback, accepted, events, correlation.unitId))
            }
        }
        if (fault?.answer.kind === 'accepted-then-status') {
            return sesError(fault.answer.answer)
        }
        const reply = { status: 200, body: { MessageId: messageId } }
        if (fault?.answer.kind === 'hold-answer') {
            return { heldBy: fault.id, reply }
        }
        return fault?.answer.kind === 'ambiguous' ? 'drop-connection' : reply
    }

    const posting = new Set<Promise<void>>()

    const postInBackground = (post: () => Promise<void>): void => {
        const posted = new Promise<void>((resolve) => setImmediate(resolve)).then(post)
        posting.add(posted)
        void posted.finally(() => posting.delete(posted))
    }

    const postedOrDeadline = async (until: number): Promise<void> => {
        const deadline = new AbortController()
        await Promise.race([
            Promise.allSettled(posting),
            sleep(until - performance.now(), undefined, { signal: deadline.signal }).catch(() => undefined),
        ])
        deadline.abort()
    }

    const sendFeedback = async (
        { signer, url }: Feedback,
        message: SesMessage,
        events: FeedbackEvent[],
        unitId: string | undefined,
        fault?: string
    ): Promise<void> => {
        if (message.configurationSet === undefined) {
            truth.append({
                kind: 'ses.feedback',
                status: 0,
                fault,
                unitId,
                detail: { error: 'The send names no configuration set, so SES publishes no events for it.' },
            })
            return
        }
        for (const event of events) {
            const { envelope, eventType, bouncedRecipients } = notificationOf(message, event, signer)
            const postedAt = new Date().toISOString()
            const started = performance.now()
            const answer = await postFeedback(url, envelope)
            truth.append({
                kind: 'ses.feedback',
                status: answer.status,
                fault,
                unitId,
                detail: {
                    error: answer.error,
                    feedback: {
                        eventType,
                        snsMessageId: envelope.MessageId,
                        sesMessageId: message.messageId,
                        postedAt,
                        durationMs: performance.now() - started,
                        ...(answer.bodyUnread ? { bodyUnread: true as const } : {}),
                        ...(bouncedRecipients ? { bouncedRecipients } : {}),
                    },
                },
            })
        }
    }

    let plan: FeedbackPlan | undefined

    const missingForFeedback = (): string =>
        signer ? 'no feedback URL' : 'no certificate directory to sign feedback with'

    const planFeedback = (body: unknown): Reply => {
        const parsed = FeedbackShares.safeParse(body)
        if (!parsed.success) {
            return { status: 400, body: { problems: problemsOf(parsed.error, 'feedback') } }
        }
        if (!feedback) {
            return { status: 400, body: { problems: [`feedback: the edge has ${missingForFeedback()}`] } }
        }
        plan = new FeedbackPlan(parsed.data)
        return { status: 204 }
    }

    const addCardFault = (body: unknown): Reply => {
        const parsed = CardFault.safeParse(body)
        if (!parsed.success) {
            return { status: 400, body: { problems: problemsOf(parsed.error, 'fault') } }
        }
        const rule = ruleOf(parsed.data)
        if (rule.answer.kind === 'bounce' && !feedback) {
            const missing = signer ? 'a feedback URL' : 'a certificate directory to sign feedback with'
            return { status: 400, body: { problems: [`params.type: a bounce needs an edge with ${missing}`] } }
        }
        return { status: 201, body: { id: faults.add(rule) } }
    }

    const held = new Map<string, { res: http.ServerResponse; reply: Reply }[]>()

    const answerHeld = (id: string): void => {
        for (const { res, reply } of held.get(id) ?? []) {
            if (!res.destroyed && res.socket && !res.socket.destroyed) {
                respond(res, reply)
            }
        }
        held.delete(id)
    }

    const removeFault = (id: string): boolean => {
        const removed = faults.remove(id)
        answerHeld(id)
        return removed
    }

    const clearFaults = (): void => {
        faults.clear()
        ;[...held.keys()].forEach(answerHeld)
    }

    const route = (req: http.IncomingMessage, url: URL, body: unknown): Reply | Silence | Held => {
        const faultId = /^\/_faults\/([^/]+)$/.exec(url.pathname)?.[1]
        switch (`${req.method} ${faultId === undefined ? url.pathname : '/_faults/:id'}`) {
            case `POST ${SEND_EMAIL_PATH}`:
                return sendEmail(body)
            case 'GET /_truth/head':
                return { status: 200, body: { ...truth.head(), feedbackInFlight: posting.size } }
            case 'GET /_health':
                return { status: 200, body: { ok: true } }
            case 'GET /_truth':
                return {
                    status: 200,
                    body: truth.page(
                        integerAtLeast(url.searchParams.get('after'), 0, 0),
                        integerAtLeast(url.searchParams.get('limit'), 1, TRUTH_PAGE_LIMIT)
                    ),
                }
            case 'POST /_faults':
                return addCardFault(body)
            case 'PUT /_feedback':
                return planFeedback(body)
            case 'DELETE /_feedback':
                plan = undefined
                return { status: 204 }
            case 'DELETE /_faults':
                clearFaults()
                return { status: 204 }
            case 'DELETE /_faults/:id':
                return { status: removeFault(faultId!) ? 204 : 404 }
            default:
                return sesError({
                    status: 404,
                    type: 'NotFoundException',
                    message: `No route for ${req.method} ${url.pathname}`,
                })
        }
    }

    const handle = async (req: http.IncomingMessage, res: http.ServerResponse): Promise<void> => {
        const body = parseBody(await text(req))
        if (body === undefined) {
            respond(res, { status: 400, body: { message: 'The body is not JSON.' } })
            return
        }
        const url = URL.parse(req.url ?? '/', 'http://edge')
        if (url === null) {
            respond(res, { status: 400, body: { message: 'The request target is not a URL.' } })
            return
        }
        if (req.method === 'GET' && url.pathname === '/_truth/head') {
            const until = performance.now() + headWaitOf(url.searchParams.get('waitMs'))
            while (posting.size > 0 && performance.now() < until) {
                await postedOrDeadline(until)
            }
        }
        const reply = route(req, url, body)
        if (reply === 'drop-connection') {
            req.socket.destroy()
        } else if (reply === 'stalled-body') {
            res.writeHead(200, { 'content-type': 'application/json' }).write('{"MessageId":')
        } else if (reply !== 'no-answer' && 'heldBy' in reply) {
            held.set(reply.heldBy, [...(held.get(reply.heldBy) ?? []), { res, reply: reply.reply }])
        } else if (reply !== 'no-answer') {
            respond(res, reply)
        }
    }

    const receive = async (req: http.IncomingMessage, res: http.ServerResponse): Promise<void> => {
        await text(req)
        const host = (req.headers.host ?? '').replace(/:\d+$/, '')
        const target = req.url ?? '/'
        if (signer && host === signer.host && req.method === 'GET' && target === SIGNING_CERT_PATH) {
            res.writeHead(200, { 'content-type': 'application/x-pem-file' }).end(signer.leaf.cert)
            return
        }
        if (host !== WEBHOOK_HOST) {
            respond(res, { status: 404, body: { message: `The edge serves nothing at ${host}${target}` } })
            return
        }
        const [, unitId, actionId] = /^\/u\/([^/?]+)\/([^/?]+)/.exec(target) ?? []
        const fault = faults.takeWebhook(host, hitOf(unitId, `${host}${target.split('?')[0]}`))
        if (fault?.answer.kind === 'webhook-ambiguous' && !fault.answer.accepted) {
            req.socket.destroy()
            return
        }
        const status = fault?.answer.kind === 'webhook-status' ? fault.answer.status : 200
        truth.append({
            kind: 'webhook',
            status,
            fault: fault?.name,
            unitId,
            actionId,
            detail: { request: { method: req.method ?? 'GET', host, path: target } },
        })
        if (fault?.answer.kind === 'webhook-ambiguous') {
            req.socket.destroy()
            return
        }
        respond(res, { status, body: fault ? { message: `${fault.name} answered ${status}` } : { ok: true } })
    }

    const serve =
        (handler: typeof handle) =>
        (req: http.IncomingMessage, res: http.ServerResponse): void => {
            handler(req, res).catch((error: unknown) => {
                if (res.headersSent || req.socket.destroyed) {
                    res.destroy()
                    return
                }
                respond(
                    res,
                    sesError({ status: 500, type: 'InternalFailure', message: `The edge failed: ${String(error)}` })
                )
            })
        }

    const server = http.createServer(serve(handle))
    const region = options.region ?? 'us-east-1'
    const snsHost = `sns.${region}.amazonaws.com`
    const certificates = options.caDir ? await createCertificates(options.caDir, [WEBHOOK_HOST, snsHost]) : undefined
    const snsLeaf = certificates?.leaves.get(snsHost)
    const signer: SnsSigner | undefined = snsLeaf && { host: snsHost, region, leaf: snsLeaf }
    const feedback: Feedback | undefined =
        signer && options.feedbackUrl ? { signer, url: options.feedbackUrl } : undefined
    const proxy: Proxy | undefined =
        certificates && serveConnect(server, certificates.leaves, http.createServer(serve(receive)))
    await new Promise<void>((resolve, reject) => {
        server.once('error', reject)
        server.listen(options.port, '127.0.0.1', () => {
            server.off('error', reject)
            resolve()
        })
    })
    const { port } = server.address() as AddressInfo
    // One proxy per Cyclotron database, opened when a card first routes roles through the edge to it.
    const pgProxies = new Map<string, Promise<PgProxy>>()
    const opened = (proxies: Map<string, Promise<PgProxy>>, upstream: string, start: () => Promise<PgProxy>) => {
        const proxy = proxies.get(upstream) ?? start()
        proxies.set(upstream, proxy)
        proxy.catch(() => proxies.delete(upstream))
        return proxy
    }
    const pgProxyOf = (upstream: string): Promise<PgProxy> =>
        opened(pgProxies, upstream, () => startPgProxy(upstream, faults))
    // One proxy per read database, opened when a card first routes the events consumer's reads through the edge.
    const pgReaders = new Map<string, Promise<PgProxy>>()
    const pgReaderOf = (upstream: string): Promise<PgProxy> =>
        opened(pgReaders, upstream, () =>
            startPgProxy(upstream, NO_PG_FAULTS, {
                throttle: () => faults.pgReadThrottle(),
                poolExhausted: () => faults.pgReadPoolExhausted(),
            })
        )

    return {
        url: `http://127.0.0.1:${port}`,
        caCertPath: certificates?.caCertPath,
        pgProxyOf: async (upstream) => (await pgProxyOf(upstream)).url,
        pgReaderOf: async (upstream) => (await pgReaderOf(upstream)).url,
        pgReadBytes: async () => {
            const readers = await Promise.all(pgReaders.values())
            return { at: Date.now(), bytes: readers.reduce((sum, reader) => sum + reader.bytesSent(), 0) }
        },
        sent,
        addFault: (rule) => faults.add(rule),
        setConfigurationSets: (sets) => {
            configurationSets = sets
        },
        firstAppliedAt: (faultId) => faults.firstAppliedAt(faultId),
        hitsOf: (faultId) => faults.hitsOf(faultId),
        removeFault: (faultId) => void removeFault(faultId),
        hold: (rule) => {
            const id = faults.add(rule)
            return holdOf(
                {
                    firstAppliedAt: () => Promise.resolve(faults.firstAppliedAt(id)),
                    hits: () => Promise.resolve(faults.hitsOf(id)),
                    remove: () => Promise.resolve(void removeFault(id)),
                },
                observedWithinMsOf(rule)
            )
        },
        clearFaults,
        close: async () => {
            proxy?.close()
            await Promise.all(
                [...pgProxies.values(), ...pgReaders.values()].map((pg) =>
                    pg.then(
                        (started) => started.close(),
                        () => undefined
                    )
                )
            )
            server.closeAllConnections()
            await new Promise<void>((resolve) => server.close(() => resolve()))
        },
    }
}
