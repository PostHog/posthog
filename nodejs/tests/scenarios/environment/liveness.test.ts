import { watchLiveness } from './liveness'

describe('watchLiveness', () => {
    beforeEach(() => jest.useFakeTimers())
    afterEach(() => jest.useRealTimers())

    it.each<[string, string, (call: number, timeoutMs: number) => number, number]>([
        [
            'a probe that waits out its timeout does not push the next one back',
            '5s',
            (_call, timeoutMs) => timeoutMs,
            25_000,
        ],
        [
            'a probe that outlasts the period is followed at once, and the next one keeps the period',
            '15s',
            (call, timeoutMs) => (call === 0 ? timeoutMs : 0),
            20_000,
        ],
    ])('starts probes on the period as the kubelet does: %s', async (_story, timeout, waitsMs, killAfterMs) => {
        const killedAt: number[] = []
        const kill = (): void => {
            killedAt.push(Date.now())
        }
        let calls = 0
        const fails = (_url: string, timeoutMs: number): Promise<boolean> => {
            const waitMs = waitsMs(calls++, timeoutMs)
            return waitMs === 0
                ? Promise.resolve(false)
                : new Promise((resolve) => setTimeout(() => resolve(false), waitMs))
        }
        const liveness = { period: '10s', timeout, failures: 3, initialDelay: '0s' }
        const startedAt = Date.now()
        const watch = watchLiveness('http://127.0.0.1:1/_health', liveness, kill, fails)

        await jest.advanceTimersByTimeAsync(60_000)

        expect(killedAt.map((at) => at - startedAt)).toEqual([killAfterMs])
        watch.stop()
    })
})
