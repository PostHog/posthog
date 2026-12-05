import { ProviderEdge, startProviderEdge } from '.'
import net from 'net'
import { Client, DatabaseError } from 'pg'

import { defaultConfig } from '~/common/config/config'
import { waitForExpect } from '~/tests/helpers/expectations'

import { ruleOf } from './faults'

const UPSTREAM = defaultConfig.CYCLOTRON_NODE_DATABASE_URL!
const UNDEFINED_TABLE = '42P01'
const IN_FAILED_TRANSACTION = '25P02'

const CONNECTION_LOST = 'connection lost'

const codeOf = (error: unknown): string => (error instanceof DatabaseError && error.code ? error.code : CONNECTION_LOST)

const frame = (type: string, ...parts: Buffer[]): Buffer => {
    const body = Buffer.concat(parts)
    const header = Buffer.alloc(5)
    header.write(type, 0)
    header.writeInt32BE(body.length + 4, 1)
    return Buffer.concat([header, body])
}
const text = (value: string): Buffer => Buffer.from(`${value}\0`)
const int16 = (value: number): Buffer => Buffer.from([value >> 8, value & 0xff])
const int32 = (value: number): Buffer => {
    const bytes = Buffer.alloc(4)
    bytes.writeInt32BE(value)
    return bytes
}
const wire = {
    parse: (statement: string) => frame('P', text(''), text(statement), int16(0)),
    bind: () => frame('B', text(''), text(''), int16(0), int16(0), int16(0)),
    execute: () => frame('E', text(''), int32(0)),
    sync: () => frame('S'),
    flush: () => frame('H'),
    query: (statement: string) => frame('Q', text(statement)),
}

const listening = async (server: net.Server, host = '127.0.0.1'): Promise<number> => {
    await new Promise<void>((resolve) => server.listen(0, host, resolve))
    return (server.address() as net.AddressInfo).port
}

describe('the edge in front of Cyclotron', () => {
    let edge: ProviderEdge
    let client: Client

    beforeEach(async () => {
        edge = await startProviderEdge({ port: 0 })
        client = new Client({ connectionString: await edge.pgProxyOf(UPSTREAM) })
        await client.connect()
        await client.query('CREATE TEMP TABLE cyclotron_jobs (id int)')
    })

    afterEach(async () => {
        await client.end().catch(() => undefined)
        await edge.close()
    })

    test.each([
        ['with parameters', 'INSERT INTO cyclotron_jobs VALUES ($1)', [1]],
        ['as a simple query', 'INSERT INTO cyclotron_jobs VALUES (1)', []],
    ])('refuses the enqueues its dose takes %s, and passes every other statement', async (_, insert, values) => {
        edge.addFault(ruleOf({ name: 'pg.enqueue_refused', dose: { count: 1 } }))

        const refused = await client.query(insert, values).then(() => 'inserted', codeOf)
        await client.query(insert, values)

        expect(refused).toBe(UNDEFINED_TABLE)
        expect((await client.query('SELECT count(*)::int AS rows FROM cyclotron_jobs')).rows).toEqual([{ rows: 1 }])
    })

    test('leaves the transaction a refused enqueue fails to Postgres', async () => {
        edge.addFault(ruleOf({ name: 'pg.enqueue_refused', dose: { count: 1 } }))

        await client.query('BEGIN')
        const refused = await client.query('INSERT INTO cyclotron_jobs VALUES ($1)', [1]).then(() => 'inserted', codeOf)
        const after = await client.query('SELECT 1').then(() => 'answered', codeOf)
        await client.query('ROLLBACK')
        await client.query('INSERT INTO cyclotron_jobs VALUES ($1)', [2])

        expect([refused, after]).toEqual([UNDEFINED_TABLE, IN_FAILED_TRANSACTION])
        expect((await client.query('SELECT id FROM cyclotron_jobs')).rows).toEqual([{ id: 2 }])
    })

    test.each([
        ['a table whose name only starts like it', 'cyclotron_jobs$shadow', 'inserted'],
        ['a table in a schema of its name', 'cyclotron_jobs.audit', UNDEFINED_TABLE],
    ])('passes an insert into %s, and keeps the dose', async (_, table, answer) => {
        edge.addFault(ruleOf({ name: 'pg.enqueue_refused', dose: { count: 1 } }))
        await client.query('CREATE TEMP TABLE cyclotron_jobs$shadow (id int)')

        const other = await client.query(`INSERT INTO ${table} VALUES (1)`).then(() => 'inserted', codeOf)
        const enqueue = await client.query('INSERT INTO cyclotron_jobs VALUES (1)').then(() => 'inserted', codeOf)

        expect([other, enqueue]).toEqual([answer, UNDEFINED_TABLE])
    })

    test('drops open connections and refuses new ones while the writer is down, and serves again once it is back', async () => {
        const faultId = edge.addFault(ruleOf({ name: 'pg.writer_down' }))
        client.on('error', () => undefined)
        const connectedWhileDown = new Client({ connectionString: await edge.pgProxyOf(UPSTREAM) })
        connectedWhileDown.on('error', () => undefined)

        const open = await client.query('SELECT 1').then(() => 'answered', codeOf)
        const fresh = await connectedWhileDown.connect().then(() => 'connected', codeOf)
        const observed = edge.firstAppliedAt(faultId)
        edge.removeFault(faultId)
        const back = new Client({ connectionString: await edge.pgProxyOf(UPSTREAM) })
        try {
            await back.connect()
            const answer = (await back.query('SELECT 1 AS up')).rows

            expect([open, fresh, answer]).toEqual([CONNECTION_LOST, CONNECTION_LOST, [{ up: 1 }]])
            expect(observed).toEqual(expect.any(Number))
        } finally {
            await back.end()
        }
    })

    test('refuses to proxy a database URL whose query names its endpoint', async () => {
        await expect(edge.pgProxyOf(`${UPSTREAM}?host=127.0.0.2`)).rejects.toThrow('names host in its query')
    })

    test('reaches a database whose URL names an IPv6 address', async () => {
        const target = new URL(UPSTREAM)
        const forwarder = net.createServer((inbound) => {
            const outbound = net.connect({ host: target.hostname, port: Number(target.port || 5432) })
            inbound.pipe(outbound).pipe(inbound)
            inbound.on('error', () => outbound.destroy())
            outbound.on('error', () => inbound.destroy())
        })
        const literal = new URL(UPSTREAM)
        literal.hostname = '[::1]'
        literal.port = String(await listening(forwarder, '::1'))
        const ipv6 = new Client({ connectionString: await edge.pgProxyOf(literal.toString()) })
        ipv6.on('error', () => undefined)
        try {
            const answer = await ipv6
                .connect()
                .then(() => ipv6.query('SELECT 1 AS up'))
                .then(({ rows }) => rows, codeOf)

            expect(answer).toEqual([{ up: 1 }])
        } finally {
            await ipv6.end().catch(() => undefined)
            forwarder.close()
        }
    })

    test('marks the fault observed once a refusal reaches the client, and not when the connection closes first', async () => {
        const target = new URL(UPSTREAM)
        let cut = false
        const relay = net.createServer((inbound) => {
            const outbound = net.connect({ host: target.hostname, port: Number(target.port || 5432) })
            let sent = ''
            inbound.on('data', (chunk: Buffer) => {
                sent += chunk.toString('latin1')
                if (!cut && sent.includes('cyclotron_jobs_refused_')) {
                    cut = true
                    inbound.destroy()
                    outbound.destroy()
                    return
                }
                outbound.write(chunk)
            })
            outbound.on('data', (chunk: Buffer) => inbound.write(chunk))
            for (const [socket, other] of [
                [inbound, outbound],
                [outbound, inbound],
            ]) {
                socket.on('error', () => other.destroy())
                socket.on('close', () => other.destroy())
            }
        })
        const relayed = new URL(UPSTREAM)
        relayed.hostname = '127.0.0.1'
        relayed.port = String(await listening(relay))
        const cutEdge = await startProviderEdge({ port: 0 })
        const faultId = cutEdge.addFault(ruleOf({ name: 'pg.enqueue_refused', dose: { count: 2 } }))
        const proxy = await cutEdge.pgProxyOf(relayed.toString())
        const clients: Client[] = []
        const connected = async (): Promise<Client> => {
            const next = new Client({ connectionString: proxy })
            next.on('error', () => undefined)
            clients.push(next)
            await next.connect()
            await next.query('CREATE TEMP TABLE cyclotron_jobs (id int)')
            return next
        }
        try {
            const first = await (await connected())
                .query('INSERT INTO cyclotron_jobs VALUES (1)')
                .then(() => 'inserted', codeOf)
            const observedAfterCut = cutEdge.firstAppliedAt(faultId)
            const second = await (await connected())
                .query('INSERT INTO cyclotron_jobs VALUES (1)')
                .then(() => 'inserted', codeOf)

            expect([first, observedAfterCut, second]).toEqual([CONNECTION_LOST, undefined, UNDEFINED_TABLE])
            expect(cutEdge.firstAppliedAt(faultId)).toEqual(expect.any(Number))
        } finally {
            await Promise.all(clients.map((each) => each.end().catch(() => undefined)))
            await cutEdge.close()
            relay.close()
        }
    })

    describe('with a commit reply lost', () => {
        let direct: Client
        let schema: string
        let opened: Client[]

        const rowsOf = async (): Promise<number[]> =>
            (await direct.query(`SELECT id FROM ${schema}.cyclotron_jobs ORDER BY id`)).rows.map(({ id }) => id)

        const proxied = async (): Promise<Client> => {
            const next = new Client({ connectionString: await edge.pgProxyOf(UPSTREAM) })
            next.on('error', () => undefined)
            opened.push(next)
            await next.connect()
            await next.query(`SET search_path TO ${schema}`)
            return next
        }

        // Signs in with pg, then takes over its socket, so a test can send frames pg never sends in this order.
        const raw = async (): Promise<{
            send(...frames: Buffer[]): void
            replies(): string
            closed: Promise<void>
        }> => {
            const socket = (
                (await proxied()) as unknown as {
                    connection: { stream: net.Socket }
                }
            ).connection.stream
            socket.removeAllListeners('data')
            let pending = Buffer.alloc(0)
            let types = ''
            socket.on('data', (chunk: Buffer) => {
                pending = Buffer.concat([pending, chunk])
                while (pending.length >= 5 && pending.length >= pending.readInt32BE(1) + 1) {
                    types += String.fromCharCode(pending[0])
                    pending = pending.subarray(pending.readInt32BE(1) + 1)
                }
            })
            return {
                send: (...frames) => socket.write(Buffer.concat(frames)),
                replies: () => types,
                closed: new Promise((resolve) => socket.once('close', () => resolve())),
            }
        }

        beforeEach(async () => {
            opened = []
            schema = `edge_commit_${Math.random().toString(36).slice(2)}`
            direct = new Client({ connectionString: UPSTREAM })
            await direct.connect()
            await direct.query(`CREATE SCHEMA ${schema}`)
            await direct.query(`CREATE TABLE ${schema}.cyclotron_jobs (id int)`)
        })

        afterEach(async () => {
            await Promise.all(opened.map((each) => each.end().catch(() => undefined)))
            await direct.query(`DROP SCHEMA ${schema} CASCADE`)
            await direct.end()
        })

        test.each<[string, [string, unknown[]][]]>([
            ['with parameters', [['INSERT INTO cyclotron_jobs VALUES ($1)', [1]]]],
            ['as a simple query', [['INSERT INTO cyclotron_jobs VALUES (1)', []]]],
            [
                'in a transaction, at its commit',
                [
                    ['BEGIN', []],
                    ['INSERT INTO cyclotron_jobs VALUES ($1)', [1]],
                    ['COMMIT', []],
                ],
            ],
        ])('commits an enqueue %s and cuts the client before its reply', async (_, statements) => {
            const faultId = edge.addFault(ruleOf({ name: 'pg.commit_reply_lost', dose: { count: 1 } }))
            const faulted = await proxied()
            const answers: string[] = []
            for (const [statement, values] of statements) {
                answers.push(await faulted.query(statement, values).then(() => 'answered', codeOf))
            }
            await (await proxied()).query('INSERT INTO cyclotron_jobs VALUES (2)')

            expect(answers.at(-1)).toBe(CONNECTION_LOST)
            expect(answers.slice(0, -1).every((answer) => answer === 'answered')).toBe(true)
            expect(edge.firstAppliedAt(faultId)).toEqual(expect.any(Number))
            expect(await rowsOf()).toEqual([1, 2])
        })

        test('keeps its dose through enqueues that do not commit', async () => {
            const faultId = edge.addFault(ruleOf({ name: 'pg.commit_reply_lost', dose: { count: 1 } }))
            const faulted = await proxied()

            const nothingInserted = await faulted
                .query('INSERT INTO cyclotron_jobs SELECT $1 WHERE false', [1])
                .then(() => 'answered', codeOf)
            await faulted.query('BEGIN')
            await faulted.query('INSERT INTO cyclotron_jobs VALUES ($1)', [1])
            const rolledBack = await faulted.query('ROLLBACK').then(() => 'answered', codeOf)
            const failed = await faulted
                .query('INSERT INTO cyclotron_jobs VALUES ($1)', ['one'])
                .then(() => 'answered', codeOf)
            const observedBeforeCommit = edge.firstAppliedAt(faultId)
            const committed = await faulted
                .query('INSERT INTO cyclotron_jobs VALUES ($1)', [3])
                .then(() => 'answered', codeOf)

            expect([nothingInserted, rolledBack, failed, observedBeforeCommit, committed]).toEqual([
                'answered',
                'answered',
                '22P02',
                undefined,
                CONNECTION_LOST,
            ])
            expect(await rowsOf()).toEqual([3])
        })

        test('passes the answers a client reads before it syncs', async () => {
            edge.addFault(ruleOf({ name: 'pg.commit_reply_lost', dose: { count: 1 } }))
            const session = await raw()

            session.send(wire.parse('INSERT INTO cyclotron_jobs VALUES (1)'), wire.flush())
            await waitForExpect(() => expect(session.replies()).toBe('1'))
            session.send(wire.bind(), wire.execute(), wire.sync())
            await session.closed

            expect(session.replies()).toBe('1')
            expect(await rowsOf()).toEqual([1])
        })

        test('spends its dose on the cycle that inserted, not on the cycles around it', async () => {
            edge.addFault(ruleOf({ name: 'pg.commit_reply_lost', dose: { count: 1 } }))
            const session = await raw()

            session.send(wire.parse('INSERT INTO cyclotron_jobs VALUES (1)'), wire.sync())
            await waitForExpect(() => expect(session.replies()).toBe('1Z'))
            session.send(wire.query('SELECT 1'), wire.query('INSERT INTO cyclotron_jobs VALUES (2)'))
            await session.closed

            expect(session.replies()).toBe('1ZTDCZ')
            expect(await rowsOf()).toEqual([2])
        })
    })

    test('closes a connection whose startup declares a length it cannot have, and keeps serving the others', async () => {
        const { hostname, port } = new URL(await edge.pgProxyOf(UPSTREAM))
        const socket = net.connect({ host: hostname, port: Number(port) })
        const malformed = Buffer.alloc(8)
        malformed.writeInt32BE(4, 0)
        malformed.writeInt32BE(196608, 4)

        socket.write(malformed)
        await new Promise((resolve) => socket.once('close', resolve))

        expect((await client.query('SELECT 1 AS up')).rows).toEqual([{ up: 1 }])
    })

    test('declines encryption, and reads the plain startup a client sends after it', async () => {
        const { hostname, port, username } = new URL(await edge.pgProxyOf(UPSTREAM))
        const socket = net.connect({ host: hostname, port: Number(port) })
        const replies: Buffer[] = []
        socket.on('data', (chunk: Buffer) => replies.push(chunk))
        const encryption = Buffer.alloc(8)
        encryption.writeInt32BE(8, 0)
        encryption.writeInt32BE(80877103, 4)
        const parameters = Buffer.from(`user\0${username}\0database\0postgres\0\0`)
        const startup = Buffer.alloc(8)
        startup.writeInt32BE(8 + parameters.length, 0)
        startup.writeInt32BE(196608, 4)

        socket.write(encryption)
        await waitForExpect(() => expect(Buffer.concat(replies).toString()).toBe('N'))
        socket.write(Buffer.concat([startup, parameters]))

        await waitForExpect(() => expect(String.fromCharCode(Buffer.concat(replies)[1])).toBe('R'))
        socket.destroy()
    })
})

describe('the edge in front of the main read database', () => {
    const READ_UPSTREAM = defaultConfig.DATABASE_URL!
    const ROW_BYTES = 100_000
    let edge: ProviderEdge
    let reader: Client

    const throttle = (params: { bytesPerSecond: number; latency?: string; poolers?: number; throttled?: number }) =>
        edge.hold(ruleOf({ name: 'pg.read_throttle', params }))

    const connected = async (): Promise<Client> => {
        const client = new Client({ connectionString: await edge.pgReaderOf(READ_UPSTREAM) })
        client.on('error', () => undefined)
        await client.connect()
        return client
    }

    const timedRead = async (client: Client): Promise<{ bytes: number; tookMs: number }> => {
        const startedAt = performance.now()
        const { rows } = await client.query('SELECT repeat($1::text, $2::int) AS payload', ['x', ROW_BYTES])
        return { bytes: rows[0].payload.length, tookMs: performance.now() - startedAt }
    }

    beforeEach(async () => {
        edge = await startProviderEdge({ port: 0 })
        reader = new Client({ connectionString: await edge.pgReaderOf(READ_UPSTREAM) })
        await reader.connect()
    })

    afterEach(async () => {
        await reader.end().catch(() => undefined)
        await edge.close()
    })

    test('sends a read no faster than the throttle allows, and observes the throttle once it holds bytes back', async () => {
        const held = throttle({ bytesPerSecond: ROW_BYTES / 2 })

        const read = await timedRead(reader)

        expect(read.bytes).toBe(ROW_BYTES)
        expect(read.tookMs).toBeGreaterThanOrEqual(1500)
        expect(await held.observed()).toBe(true)
    })

    test('observes the throttle from a first read later than a held answer would be, since the reader reads on its own schedule', async () => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        const released = new AbortController()
        try {
            const observed = throttle({ bytesPerSecond: 10 ** 9, latency: '10ms' }).observed(released.signal)
            clock.mockReturnValue(start + 30_000)
            await reader.query('SELECT 1')
            clock.mockReturnValue(start + 60_000)
            released.abort()

            expect(await observed).toBe(true)
        } finally {
            clock.mockRestore()
        }
    })

    test('counts the bytes the read database sends its clients', async () => {
        const before = await edge.pgReadBytes()

        await timedRead(reader)

        expect((await edge.pgReadBytes()).bytes - before.bytes).toBeGreaterThanOrEqual(ROW_BYTES)
    })

    test('holds an answer back for the latency, and lets it pass once the throttle is released', async () => {
        const held = throttle({ bytesPerSecond: 10 ** 9, latency: '60m' })
        let answered = false
        const query = reader.query('SELECT 1').then(() => {
            answered = true
        })

        expect(await held.observed()).toBe(true)
        expect(answered).toBe(false)
        await held.release()
        await query
    })

    test('passes an answer once the throttle that held it ends, though another throttle starts at once from the same rule', async () => {
        const rule = ruleOf({ name: 'pg.read_throttle', params: { bytesPerSecond: 10 ** 9, latency: '60m' } })
        const first = edge.hold(rule)
        const query = reader.query('SELECT 1 AS one')
        expect(await first.observed()).toBe(true)

        await first.release()
        edge.hold(rule)

        expect((await query).rows).toEqual([{ one: 1 }])
    })

    test('starts a new throttle on a free link, though the one before it left a backlog', async () => {
        const first = throttle({ bytesPerSecond: ROW_BYTES / 100 })
        const backlog = timedRead(reader)
        expect(await first.observed()).toBe(true)

        await first.release()
        const releasedAt = performance.now()
        throttle({ bytesPerSecond: 10 ** 9 })
        await backlog

        expect(performance.now() - releasedAt).toBeLessThan(1500)
    })

    test('closes the database connection of a reader that leaves while its answer is held', async () => {
        const name = 'chaoshog-reader-that-leaves'
        const leaving = new Client({ connectionString: await edge.pgReaderOf(READ_UPSTREAM), application_name: name })
        await leaving.connect()
        const held = throttle({ bytesPerSecond: ROW_BYTES })
        const answer = leaving.query('SELECT repeat($1::text, $2::int)', ['x', 200 * ROW_BYTES]).catch(() => undefined)
        expect(await held.observed()).toBe(true)

        const left = leaving.end()

        const direct = new Client({ connectionString: READ_UPSTREAM })
        await direct.connect()
        try {
            await waitForExpect(async () => {
                const { rows } = await direct.query(
                    'SELECT count(*)::int AS open FROM pg_stat_activity WHERE application_name = $1',
                    [name]
                )
                expect(rows[0].open).toBe(0)
            })
        } finally {
            await direct.end()
        }
        await Promise.all([left, answer])
    })

    test('stops observing a throttle once it is released, though no read reached it', async () => {
        const held = throttle({ bytesPerSecond: 10 ** 9 })
        const observed = held.observed()

        await held.release()

        expect(await observed).toBe(false)
    })

    test('lets a client log in unthrottled, as a pooler answers a login itself', async () => {
        const held = throttle({ bytesPerSecond: 1, latency: '60m' })
        const late = new Client({ connectionString: await edge.pgReaderOf(READ_UPSTREAM) })

        await late.connect()
        await late.end()

        expect(await held.observed(AbortSignal.timeout(100))).toBe(false)
    })

    test('throttles only the connections that land on a throttled pooler, and keeps each connection on its pooler', async () => {
        throttle({ bytesPerSecond: 10 ** 9, latency: '60m', poolers: 2, throttled: 1 })
        const throttledRead = reader.query('SELECT 1').then(
            () => 'answered',
            () => 'cut'
        )

        const other = await connected()
        await other.query('SELECT 1')
        await other.query('SELECT 1')
        await other.end()

        expect(await Promise.race([throttledRead, Promise.resolve('pending')])).toBe('pending')
    })

    test.each([
        ['keeps a connection on the pooler it first had when a later throttle names more poolers', 2, 3, 1],
        ['wraps a connection whose pooler a later throttle with fewer poolers lacks onto one it has', 3, 2, 2],
    ])('%s', async (_name, firstPoolers, laterPoolers, laterThrottled) => {
        const third = await Promise.all([connected(), connected()]).then(([second, third]) => {
            void second.end()
            return third
        })
        const first = throttle({ bytesPerSecond: 10 ** 9, poolers: firstPoolers, throttled: 1 })
        await third.query('SELECT 1')
        await first.release()

        const later = throttle({
            bytesPerSecond: 10 ** 9,
            latency: '60m',
            poolers: laterPoolers,
            throttled: laterThrottled,
        })
        void third.query('SELECT 1').catch(() => undefined)

        expect(await later.observed(AbortSignal.timeout(3000))).toBe(true)
        third.end().catch(() => undefined)
    })

    test.each([
        [
            'answers a query with the pooler wait timeout once its wait ends, though the fault ends before the next recheck, and closes the connection',
            1700,
        ],
        ['passes a query whose fault ends before its wait does, though no recheck came in between', 1200],
    ])('%s', async (_name, releaseAfterMs) => {
        const start = Date.now()
        const clock = jest.spyOn(Date, 'now').mockReturnValue(start)
        try {
            const held = edge.hold(ruleOf({ name: 'pg.read_pool_exhausted', params: { wait: '1500ms' } }))
            const client = await connected()
            const closedByProxy = new Promise((resolve) => client.once('end', resolve))
            const read = client.query('SELECT 1 AS one').catch((error: unknown) => error)
            expect(await held.observed()).toBe(true)

            clock.mockReturnValue(start + releaseAfterMs)
            await held.release()
            // The next recheck runs late, when the wait is over in both cases.
            clock.mockReturnValue(start + 2000)

            if (releaseAfterMs < 1500) {
                expect(await read).toMatchObject({ rows: [{ one: 1 }] })
                await client.end()
            } else {
                expect(await read).toMatchObject({ code: '08P01', message: 'query_wait_timeout' })
                await closedByProxy
            }
        } finally {
            clock.mockRestore()
        }
    })

    test.each([
        ['passes a query the exhausted pool holds once the fault ends', false],
        [
            'passes a query the exhausted pool holds once its fault ends, though another one starts at once from the same rule',
            true,
        ],
    ])('%s', async (_name, nextStartsAtOnce) => {
        const rule = ruleOf({ name: 'pg.read_pool_exhausted', params: { wait: '60m' } })
        const held = edge.hold(rule)
        const client = await connected()
        const read = client.query('SELECT 1 AS one')
        expect(await held.observed()).toBe(true)

        await held.release()
        if (nextStartsAtOnce) {
            edge.hold(rule)
        }

        expect((await read).rows).toEqual([{ one: 1 }])
        await client.end()
    })

    test('answers a client in an open transaction while the pool is exhausted, as its transaction holds a server', async () => {
        const client = await connected()
        await client.query('BEGIN')
        edge.hold(ruleOf({ name: 'pg.read_pool_exhausted', params: { wait: '60m' } }))

        expect((await client.query('SELECT 1 AS one')).rows).toEqual([{ one: 1 }])
        await client.query('COMMIT')
        await client.end()
    })

    test('lets an idle client leave while the pool is exhausted, without answering it a wait timeout', async () => {
        const held = edge.hold(ruleOf({ name: 'pg.read_pool_exhausted', params: { wait: '100ms' } }))
        const client = await connected()
        const observed = held.observed()

        await client.end()
        await held.release()

        expect(await observed).toBe(false)
    })

    test('leaves the Cyclotron proxy unthrottled', async () => {
        const held = throttle({ bytesPerSecond: ROW_BYTES / 2 })
        const cyclotron = new Client({ connectionString: await edge.pgProxyOf(READ_UPSTREAM) })
        await cyclotron.connect()

        await timedRead(cyclotron).finally(() => cyclotron.end())

        expect(await held.observed(AbortSignal.timeout(100))).toBe(false)
    })
})
