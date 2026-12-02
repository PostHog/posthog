import { AddressInfo, Socket, createConnection, createServer } from 'net'

export type HeldConnection = {
    held: Promise<void>
    release: () => void
}

export type PostgresProxy = {
    url: string
    connections: () => number
    hold: (fragment: string) => HeldConnection
    stall: () => Promise<void>
    serverClosed: () => Promise<void>
    resume: () => void
    close: () => Promise<void>
}

type Connection = {
    sent: string
    requestedWhileStalled: boolean
    heldReplies?: Buffer[]
    downstream: Socket
}

export const startPostgresProxy = async (databaseUrl: string): Promise<PostgresProxy> => {
    const target = new URL(databaseUrl)
    const sockets: Socket[] = []
    const holds: { fragment: string; connection?: Connection; resolve: () => void }[] = []
    let stalled = false
    let requestWhileStalled: (() => void) | undefined
    const serverCloseWaiters: (() => void)[] = []
    let connections = 0
    const server = createServer((downstream) => {
        connections++
        const connection: Connection = { sent: '', requestedWhileStalled: false, downstream }
        const upstream = createConnection(Number(target.port || 5432), target.hostname)
        sockets.push(downstream, upstream)
        downstream.on('data', (chunk: Buffer) => {
            connection.sent += chunk.toString('latin1')
            for (const hold of holds) {
                if (!hold.connection && connection.sent.includes(hold.fragment)) {
                    hold.connection = connection
                    connection.heldReplies = []
                    hold.resolve()
                }
            }
            upstream.write(chunk)
            if (stalled) {
                connection.requestedWhileStalled = true
                requestWhileStalled?.()
            }
        })
        upstream.on('data', (chunk: Buffer) => {
            if (connection.heldReplies) {
                connection.heldReplies.push(chunk)
            } else if (!stalled) {
                downstream.write(chunk)
            }
        })
        downstream.on('error', () => undefined)
        upstream.on('error', () => undefined)
        downstream.on('close', () => {
            if (!stalled) {
                upstream.destroy()
            }
        })
        upstream.on('close', () => {
            if (stalled) {
                if (connection.requestedWhileStalled) {
                    serverCloseWaiters.splice(0).forEach((resolve) => resolve())
                }
            } else {
                downstream.destroy()
            }
        })
    })
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
    const url = new URL(databaseUrl)
    url.hostname = '127.0.0.1'
    url.port = String((server.address() as AddressInfo).port)
    return {
        url: url.toString(),
        connections: () => connections,
        hold: (fragment) => {
            const hold: (typeof holds)[number] = { fragment, resolve: () => undefined }
            const held = new Promise<void>((resolve) => {
                hold.resolve = resolve
            })
            holds.push(hold)
            return {
                held,
                release: () => {
                    holds.splice(holds.indexOf(hold), 1)
                    const connection = hold.connection
                    if (connection?.heldReplies) {
                        connection.heldReplies.forEach((chunk) => connection.downstream.write(chunk))
                        connection.heldReplies = undefined
                    }
                },
            }
        },
        stall: () => {
            stalled = true
            return new Promise<void>((resolve) => {
                requestWhileStalled = resolve
            })
        },
        serverClosed: () => new Promise<void>((resolve) => serverCloseWaiters.push(resolve)),
        resume: () => {
            stalled = false
        },
        close: async () => {
            sockets.forEach((socket) => socket.destroy())
            await new Promise<void>((resolve) => server.close(() => resolve()))
        },
    }
}
