import { AddressInfo, Socket, createConnection, createServer } from 'net'

export type PostgresProxy = {
    url: string
    connections: () => number
    requestContaining: (fragment: string) => Promise<void>
    stall: () => Promise<void>
    serverClosed: () => Promise<void>
    resume: () => void
    close: () => Promise<void>
}

export const startPostgresProxy = async (databaseUrl: string): Promise<PostgresProxy> => {
    const target = new URL(databaseUrl)
    const sockets: Socket[] = []
    const waiters: { fragment: string; resolve: () => void }[] = []
    let stalled = false
    let requestWhileStalled: (() => void) | undefined
    const serverCloseWaiters: (() => void)[] = []
    let connections = 0
    const server = createServer((downstream) => {
        connections++
        let sent = ''
        const upstream = createConnection(Number(target.port || 5432), target.hostname)
        sockets.push(downstream, upstream)
        downstream.on('data', (chunk: Buffer) => {
            upstream.write(chunk)
            sent += chunk.toString('latin1')
            for (const waiter of waiters.filter((w) => sent.includes(w.fragment))) {
                waiters.splice(waiters.indexOf(waiter), 1)
                waiter.resolve()
            }
            if (stalled) {
                requestWhileStalled?.()
            }
        })
        upstream.on('data', (chunk) => {
            if (!stalled) {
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
                serverCloseWaiters.splice(0).forEach((resolve) => resolve())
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
        requestContaining: (fragment) => new Promise<void>((resolve) => waiters.push({ fragment, resolve })),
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
