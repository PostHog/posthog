import net, { AddressInfo } from 'net'
import { setTimeout as sleep } from 'timers/promises'

import type { ReadPoolExhausted, ReadThrottle } from './faults'

// The edge answers an encryption request "no", so the client speaks the plain wire protocol it can read.
const SSL_REQUEST = 80877103
const GSSENC_REQUEST = 80877104
const DECLINED = Buffer.from('N')
const PARSE = 'P'.charCodeAt(0)
const QUERY = 'Q'.charCodeAt(0)
const SYNC = 'S'.charCodeAt(0)
const FUNCTION_CALL = 'F'.charCodeAt(0)
const TERMINATE = 'X'.charCodeAt(0)
const ERROR_RESPONSE = 'E'.charCodeAt(0)
const COMMAND_COMPLETE = 'C'.charCodeAt(0)
const READY_FOR_QUERY = 'Z'.charCodeAt(0)
const IDLE = 'I'.charCodeAt(0)
const IN_TRANSACTION = 'T'.charCodeAt(0)
const ROLLED_BACK = Buffer.from('ROLLBACK\0')
const ROWS_INSERTED = /^INSERT \d+ [1-9]\d*\0$/
const MESSAGE_FIELD = 'M'.charCodeAt(0)
const DEFAULT_PORT = 5432
const STARTUP_MIN_BYTES = 8
// Postgres itself refuses a startup packet above 10000 bytes.
const STARTUP_MAX_BYTES = 10000
const TYPED_HEADER_BYTES = 5
const TYPED_MIN_LENGTH = 4
// pg connects to these query parameters over the URL's host and port, so a URL that names one would bypass the proxy.
const ENDPOINT_PARAMETERS = ['host', 'hostaddr', 'port']

const ENQUEUE = /^(\s*INSERT\s+INTO\s+)cyclotron_jobs(?![\w$.])/i
const REFUSED = /cyclotron_jobs_refused_([0-9a-f]{32})/

export type PgFaults = {
    refusePg(): string | undefined
    pgRefusalAnswered(token: string): void
    losePgCommitReply(): boolean
    answerPgCommitUnknown?(): boolean
    pgWriterDown(): boolean
}

export const NO_PG_FAULTS: PgFaults = {
    refusePg: () => undefined,
    pgRefusalAnswered: () => undefined,
    losePgCommitReply: () => false,
    pgWriterDown: () => false,
}

export type HeldRead<A> = { faultId: string; answer: A; applied(): void; endedAt(): number | undefined }

export type ReadFaults = {
    throttle(): HeldRead<ReadThrottle> | undefined
    poolExhausted(): HeldRead<ReadPoolExhausted> | undefined
}

const NO_READ_FAULTS: ReadFaults = { throttle: () => undefined, poolExhausted: () => undefined }

// The answers the proxy holds back for a moment: one wait in milliseconds per chunk the server sends.
type Shaper = { waitMs(bytes: number): number; heldBy(): string | undefined }

const UNSHAPED: Shaper = { waitMs: () => 0, heldBy: () => undefined }

const HOLD_RECHECK_MS = 1000

export type PgProxy = { url: string; bytesSent(): number; close(): Promise<void> }

class FrameError extends Error {}

// Reads length-prefixed frames out of a stream, copying each frame's bytes once.
function framesOf(
    headerBytes: () => number,
    lengthOf: (header: Buffer) => number,
    onFrame: (frame: Buffer) => void
): (chunk: Buffer) => void {
    let chunks: Buffer[] = []
    let buffered = 0
    let needed: number | undefined
    const flatten = (): Buffer => {
        if (chunks.length > 1) {
            chunks = [Buffer.concat(chunks, buffered)]
        }
        return chunks[0]
    }
    return (chunk) => {
        chunks.push(chunk)
        buffered += chunk.length
        for (;;) {
            if (needed === undefined) {
                if (buffered < headerBytes()) {
                    return
                }
                needed = lengthOf(flatten())
            }
            if (buffered < needed) {
                return
            }
            const pending = flatten()
            const frame = pending.subarray(0, needed)
            chunks = needed < pending.length ? [pending.subarray(needed)] : []
            buffered -= needed
            needed = undefined
            onFrame(frame)
        }
    }
}

function typedLength(header: Buffer): number {
    const length = header.readInt32BE(1)
    if (length < TYPED_MIN_LENGTH) {
        throw new FrameError(`a message declares ${length} bytes`)
    }
    return length + 1
}

function startupLength(header: Buffer): number {
    const length = header.readInt32BE(0)
    if (length < STARTUP_MIN_BYTES || length > STARTUP_MAX_BYTES) {
        throw new FrameError(`a startup packet declares ${length} bytes`)
    }
    return length
}

type Enqueue = { start: number; end: number; statement: string }

function enqueueOf(message: Buffer): Enqueue | undefined {
    const type = message[0]
    if (type !== PARSE && type !== QUERY) {
        return undefined
    }
    const start = type === PARSE ? message.indexOf(0, TYPED_HEADER_BYTES) + 1 : TYPED_HEADER_BYTES
    const end = message.indexOf(0, start)
    const statement = message.toString('utf8', start, end)
    return ENQUEUE.test(statement) ? { start, end, statement } : undefined
}

// A refused enqueue names a table that does not exist, so Postgres answers it with its own error and handles the
// transaction it fails and the rest of the client's pipeline as it would for any failed statement.
function refusedMessage(message: Buffer, { start, end, statement }: Enqueue, token: string): Buffer {
    const type = message[0]
    const body = Buffer.concat([
        message.subarray(TYPED_HEADER_BYTES, start),
        Buffer.from(statement.replace(ENQUEUE, `$1cyclotron_jobs_refused_${token}`)),
        message.subarray(end),
    ])
    const header = Buffer.alloc(TYPED_HEADER_BYTES)
    header[0] = type
    header.writeInt32BE(body.length + 4, 1)
    return Buffer.concat([header, body])
}

export function refusalTokenOf(message: Buffer): string | undefined {
    if (message[0] !== ERROR_RESPONSE) {
        return undefined
    }
    for (let at = TYPED_HEADER_BYTES; at < message.length && message[at] !== 0; ) {
        const end = message.indexOf(0, at + 1)
        if (end === -1) {
            return undefined
        }
        if (message[at] === MESSAGE_FIELD) {
            return REFUSED.exec(message.toString('utf8', at + 1, end))?.[1]
        }
        at = end + 1
    }
    return undefined
}

// Postgres has committed a transaction once it reports the connection idle again, unless a statement since the last
// report failed or ended the transaction with a rollback.
function committed(replies: Buffer[]): boolean {
    return replies.every(
        (reply) =>
            reply[0] !== ERROR_RESPONSE &&
            !(reply[0] === COMMAND_COMPLETE && reply.subarray(TYPED_HEADER_BYTES).equals(ROLLED_BACK))
    )
}

const insertedRows = (reply: Buffer): boolean =>
    reply[0] === COMMAND_COMPLETE && ROWS_INSERTED.test(reply.toString('latin1', TYPED_HEADER_BYTES))

function errorResponseOf(fields: Record<string, string>): Buffer {
    const body = Buffer.from(
        Object.entries(fields)
            .map(([code, value]) => `${code}${value}\0`)
            .join('') + '\0'
    )
    const header = Buffer.alloc(TYPED_HEADER_BYTES)
    header[0] = ERROR_RESPONSE
    header.writeInt32BE(body.length + 4, 1)
    return Buffer.concat([header, body])
}

// PgBouncer closes a client whose query waited past query_wait_timeout for a server connection with this error.
const POOL_WAIT_TIMEOUT = errorResponseOf({ S: 'ERROR', V: 'ERROR', C: '08P01', M: 'query_wait_timeout' })
const STATEMENT_COMPLETION_UNKNOWN = errorResponseOf({
    S: 'ERROR',
    V: 'ERROR',
    C: '40003',
    M: 'statement completion unknown',
})

function relay(from: net.Socket, to: net.Socket, frames: (chunk: Buffer) => void, shape: Shaper = UNSHAPED): void {
    let delivered = Promise.resolve()
    let waiting = 0
    const gone = new AbortController()
    to.once('end', () => gone.abort())
    to.once('close', () => gone.abort())
    const pass = (chunk: Buffer): void => {
        try {
            frames(chunk)
        } catch (error) {
            from.destroy(error as Error)
            return
        }
        if (to.writableNeedDrain) {
            from.pause()
            to.once('drain', () => waiting === 0 && from.resume())
        } else if (waiting === 0) {
            from.resume()
        }
    }
    // Chunks that wait keep their order, and the server meets backpressure while they wait.
    const after = (then: () => void): void => {
        delivered = delivered.then(then)
    }
    from.on('data', (chunk: Buffer) => {
        const waitMs = shape.waitMs(chunk.length)
        if (waitMs === 0 && waiting === 0) {
            pass(chunk)
            return
        }
        waiting += 1
        from.pause()
        const dueAt = performance.now() + waitMs
        const heldBy = shape.heldBy()
        after(async () => {
            // A timer counts from the time its event loop iteration started, so on a busy loop it fires early.
            while (
                performance.now() < dueAt &&
                heldBy !== undefined &&
                shape.heldBy() === heldBy &&
                !gone.signal.aborted
            ) {
                await sleep(Math.min(dueAt - performance.now(), HOLD_RECHECK_MS), undefined, {
                    signal: gone.signal,
                }).catch(() => undefined)
            }
            waiting -= 1
            if (gone.signal.aborted) {
                // The server blocks on a full socket while the edge holds its answer, so it never reads the end.
                from.destroy()
            } else {
                pass(chunk)
            }
        })
    })
    // Both sockets stay half open, so a side that finished writing still receives what the other sends it.
    from.on('end', () => after(() => to.end()))
    from.on('error', () => to.destroy())
    from.on('close', (hadError) => (hadError ? to.destroy() : after(() => to.end())))
}

// Connections spread over the poolers in turn and stay on theirs, as a load balancer spreads them. One link carries
// every connection of a throttled pooler, so the throttle's rate holds across all of them.
function shaperOf(throttle: ReadFaults['throttle']): (connection: number) => Shaper {
    const linkFreeAt = new Map<number, number>()
    let shapedBy: string | undefined
    const heldBy = (): string | undefined => throttle()?.faultId
    return (connection) => {
        let pooler: number | undefined
        const waitMs = (bytes: number): number => {
            const held = throttle()
            if (held?.faultId !== shapedBy) {
                linkFreeAt.clear()
                shapedBy = held?.faultId
            }
            if (held === undefined) {
                return 0
            }
            const { bytesPerSecond, latencyMs, poolers, throttled } = held.answer
            pooler = (pooler ?? connection) % poolers
            if (pooler >= throttled) {
                return 0
            }
            const now = Date.now()
            const freeAt = Math.max(linkFreeAt.get(pooler) ?? 0, now) + (bytes / bytesPerSecond) * 1000
            linkFreeAt.set(pooler, freeAt)
            const wait = Math.ceil(freeAt - now) + latencyMs
            if (wait > 0) {
                held.applied()
            }
            return wait
        }
        return { waitMs, heldBy }
    }
}

// A pooler with no free server holds a query until one frees up, and answers it with an error once it waited too long.
function starve(client: net.Socket, server: net.Socket, held: HeldRead<ReadPoolExhausted>, resume: () => void): void {
    held.applied()
    const deadline = Date.now() + held.answer.waitMs
    let check: NodeJS.Timeout | undefined
    const stop = (): void => clearTimeout(check)
    // A timer can run late, so the query passes only when its fault ended before the deadline, whenever the check runs.
    const recheck = (): void => {
        const endedAt = held.endedAt()
        if (endedAt !== undefined && endedAt < deadline) {
            client.off('close', stop)
            resume()
        } else if (Date.now() >= deadline) {
            client.end(POOL_WAIT_TIMEOUT)
            server.destroy()
        } else {
            check = setTimeout(recheck, Math.min(HOLD_RECHECK_MS, deadline - Date.now()))
        }
    }
    check = setTimeout(recheck, Math.min(HOLD_RECHECK_MS, held.answer.waitMs))
    client.once('close', stop)
}

function connect(client: net.Socket, server: net.Socket, faults: PgFaults, reads: ReadFaults, shape: Shaper): void {
    let started = false
    let starved: Buffer[] | undefined
    let midCycle = false
    // Postgres answers each simple query and each sync with one ReadyForQuery, in the order the client sent them, so
    // the edge pairs every answer with the cycle it closes and holds only the answers of a cycle that may commit an
    // enqueue. Answers a client reads before its sync pass at once.
    let enqueueInCycle = false
    const cycles: boolean[] = []
    let ready = false
    let inTransaction = false
    let insertedInTransaction = false
    let insertedInCycle = false
    let held: Buffer[] = []
    const fromClient = framesOf(
        () => (started ? TYPED_HEADER_BYTES : STARTUP_MIN_BYTES),
        (header) => (started ? typedLength(header) : startupLength(header)),
        (message) => {
            if (client.destroyed) {
                return
            }
            if (faults.pgWriterDown()) {
                client.destroy()
                server.destroy()
                return
            }
            if (starved !== undefined) {
                starved.push(message)
                return
            }
            if (started) {
                // A client in a transaction keeps its server connection, so only a client between transactions waits for one.
                const startsCycle =
                    ready && !inTransaction && !midCycle && cycles.length === 0 && message[0] !== TERMINATE
                const poolExhausted = startsCycle ? reads.poolExhausted() : undefined
                if (poolExhausted !== undefined) {
                    starved = [message]
                    starve(client, server, poolExhausted, () => {
                        const queued = starved ?? []
                        starved = undefined
                        queued.forEach(send)
                    })
                    return
                }
                send(message)
                return
            }
            const code = message.readInt32BE(4)
            if (code === SSL_REQUEST || code === GSSENC_REQUEST) {
                client.write(DECLINED)
                return
            }
            started = true
            server.write(message)
        }
    )
    function send(message: Buffer): void {
        const enqueue = enqueueOf(message)
        const token = enqueue && faults.refusePg()
        enqueueInCycle ||= enqueue !== undefined
        midCycle = ready
        if (message[0] === QUERY || message[0] === SYNC || message[0] === FUNCTION_CALL) {
            cycles.push(enqueueInCycle)
            enqueueInCycle = false
            midCycle = false
        }
        server.write(enqueue && token ? refusedMessage(message, enqueue, token) : message)
    }
    const answer = (message: Buffer): void => {
        const token = refusalTokenOf(message)
        client.write(message, (error) => {
            if (token !== undefined && !error) {
                faults.pgRefusalAnswered(token)
            }
        })
    }
    const fromServer = framesOf(
        () => TYPED_HEADER_BYTES,
        typedLength,
        (message) => {
            const closesCycle = message[0] === READY_FOR_QUERY
            if (closesCycle) {
                inTransaction = message[TYPED_HEADER_BYTES] !== IDLE
            }
            if (!ready) {
                ready = closesCycle
                answer(message)
                return
            }
            const enqueueCycle = cycles[0] === true
            if (held.length === 0 && !enqueueCycle && !insertedInTransaction) {
                if (closesCycle) {
                    cycles.shift()
                }
                answer(message)
                return
            }
            held.push(message)
            insertedInCycle ||= enqueueCycle && insertedRows(message)
            if (!closesCycle) {
                return
            }
            cycles.shift()
            const replies = held
            const inserted = insertedInTransaction || insertedInCycle
            held = []
            insertedInCycle = false
            const status = message[TYPED_HEADER_BYTES]
            insertedInTransaction = status === IN_TRANSACTION && inserted
            if (status === IDLE && inserted && committed(replies)) {
                if (faults.losePgCommitReply()) {
                    client.destroy()
                    server.destroy()
                    return
                }
                if (faults.answerPgCommitUnknown?.()) {
                    answer(STATEMENT_COMPLETION_UNKNOWN)
                    answer(message)
                    return
                }
            }
            replies.forEach(answer)
        }
    )
    relay(client, server, fromClient)
    // A pooler answers a login itself, so only the answers after the first ReadyForQuery cross the throttled link.
    relay(server, client, fromServer, {
        waitMs: (bytes) => (ready ? shape.waitMs(bytes) : 0),
        heldBy: () => shape.heldBy(),
    })
}

export async function startPgProxy(
    upstream: string,
    faults: PgFaults,
    reads: ReadFaults = NO_READ_FAULTS
): Promise<PgProxy> {
    const target = new URL(upstream)
    const overrides = ENDPOINT_PARAMETERS.filter((name) => target.searchParams.has(name))
    if (overrides.length > 0) {
        throw new Error(
            `The edge proxies the host and port of a Cyclotron database URL, and this one names ${overrides.join(', ')} in its query: put the endpoint in the URL's host and port.`
        )
    }
    const sockets = new Set<net.Socket>()
    const shaperFor = shaperOf(reads.throttle)
    let connections = 0
    let bytesSent = 0
    const track = (socket: net.Socket): net.Socket => {
        sockets.add(socket)
        socket.once('close', () => sockets.delete(socket))
        return socket
    }
    // A URL keeps an IPv6 address in brackets, which net would resolve as a hostname.
    const host = target.hostname.replace(/^\[(.*)\]$/, '$1')
    // A query arrives as several frames, each written on its own, and Nagle would hold each one until the peer acknowledged the last.
    const proxy = net.createServer({ allowHalfOpen: true, noDelay: true }, (client) => {
        const server = net.connect({
            host,
            port: Number(target.port || DEFAULT_PORT),
            allowHalfOpen: true,
            noDelay: true,
        })
        server.on('data', (chunk: Buffer) => (bytesSent += chunk.length))
        connect(track(client), track(server), faults, reads, shaperFor(connections++))
    })
    await new Promise<void>((resolve, reject) => {
        proxy.once('error', reject)
        proxy.listen(0, '127.0.0.1', () => {
            proxy.off('error', reject)
            resolve()
        })
    })
    const url = new URL(upstream)
    url.hostname = '127.0.0.1'
    url.port = String((proxy.address() as AddressInfo).port)
    return {
        url: url.toString(),
        bytesSent: () => bytesSent,
        close: async () => {
            for (const socket of sockets) {
                socket.destroy()
            }
            await new Promise<void>((resolve) => proxy.close(() => resolve()))
        },
    }
}
