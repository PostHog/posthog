import { electTabLeader } from './tabLeaderElection'

// Delivers each message to every other open channel with the same name, as the browser does.
class FakeBroadcastChannel {
    static open: FakeBroadcastChannel[] = []
    onmessage: ((event: MessageEvent) => void) | null = null

    constructor(public name: string) {
        FakeBroadcastChannel.open.push(this)
    }

    postMessage(data: unknown): void {
        for (const channel of FakeBroadcastChannel.open) {
            if (channel !== this && channel.name === this.name) {
                channel.onmessage?.({ data } as MessageEvent)
            }
        }
    }

    close(): void {
        FakeBroadcastChannel.open = FakeBroadcastChannel.open.filter((channel) => channel !== this)
    }
}

describe('electTabLeader without Web Locks', () => {
    beforeEach(() => {
        jest.useFakeTimers()
        FakeBroadcastChannel.open = []
        ;(globalThis as any).BroadcastChannel = FakeBroadcastChannel
    })

    afterEach(() => {
        jest.useRealTimers()
        delete (globalThis as any).BroadcastChannel
    })

    it('elects exactly one leader and hands over when it leaves', () => {
        const leadership = { first: false, second: false }
        const leaveFirst = electTabLeader('election', (isLeader) => (leadership.first = isLeader))
        jest.advanceTimersByTime(1)
        const leaveSecond = electTabLeader('election', (isLeader) => (leadership.second = isLeader))

        jest.advanceTimersByTime(5000)
        expect(leadership).toEqual({ first: true, second: false })

        leaveFirst()
        expect(leadership.second).toBe(true)

        leaveSecond()
    })
})
