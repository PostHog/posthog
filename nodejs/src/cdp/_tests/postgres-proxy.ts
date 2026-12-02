import { AddressInfo, Socket, createConnection, createServer } from 'net'

export type HeldConnection = {
    held: Promise<void>
    answered: Promise<string>
    release: () => void
}

export type PostgresProxy = {
    url: string
    connections: () => number
    hold: (fragment: string) => HeldConnection
    stall: () => Promise<void>
    resume: () => void
    close: () => Promise<void>
}

type Connection = {
    sent: string
    heldReplies?: Buffer[]
    downstream: Socket
}

const readyForQueryStatus = (replies: Buffer): string | undefined => {
    let offset = 0
    let status: string | undefined
    while (offset + 5 <= replies.length) {
        const length = replies.readInt32BE(offset + 1)
        if (offset + 1 + length > replies.length) {
            break
        }
        if (replies[offset] === 0x5a) {
            status = String.fromCharCode(replies[offset + 5])
        }
        offset += 1 + length
    }
    return status
}

export const startPostgresProxy = async (databaseUrl: string): Promise<PostgresProxy> => {
    const target = new URL(databaseUrl)
    const sockets: Socket[] = []
    type Hold = {
        fragment: string
        connection?: Connection
        resolve: () => void
        answer: (transactionStatus: string) => void
    }
    const holds: Hold[] = []
    let stalled = false
    let requestWhileStalled: (() => void) | undefined
    let connections = 0
    const server = createServer((downstream) => {
        connections++
        const connection: Connection = { sent: '', downstream }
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
                requestWhileStalled?.()
            }
        })
        upstream.on('data', (chunk: Buffer) => {
            if (connection.heldReplies) {
                connection.heldReplies.push(chunk)
                const transactionStatus = readyForQueryStatus(Buffer.concat(connection.heldReplies))
                if (transactionStatus) {
                    holds
                        .filter((hold) => hold.connection === connection)
                        .forEach((hold) => hold.answer(transactionStatus))
                }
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
            if (!stalled) {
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
            const hold: Hold = { fragment, resolve: () => undefined, answer: () => undefined }
            const held = new Promise<void>((resolve) => {
                hold.resolve = resolve
            })
            const answered = new Promise<string>((resolve) => {
                hold.answer = resolve
            })
            holds.push(hold)
            return {
                held,
                answered,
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
        resume: () => {
            stalled = false
        },
        close: async () => {
            sockets.forEach((socket) => socket.destroy())
            await new Promise<void>((resolve) => server.close(() => resolve()))
        },
    }
}
