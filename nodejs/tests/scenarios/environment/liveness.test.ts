import { watchLiveness } from './liveness'

describe('watchLiveness', () => {
    beforeEach(() => jest.useFakeTimers())
    afterEach(() => jest.useRealTimers())

    it('starts a probe every period, so a probe that waits out its timeout does not push the next one back', async () => {
        const killedAt: number[] = []
        const kill = (): void => {
            killedAt.push(Date.now())
        }
        const timesOut = (_url: string, timeoutMs: number): Promise<boolean> =>
            new Promise((resolve) => setTimeout(() => resolve(false), timeoutMs))
        const liveness = { period: '10s', timeout: '5s', failures: 3, initialDelay: '0s' }
        const watch = watchLiveness('http://127.0.0.1:1/_health', liveness, kill, timesOut)

        const startedAt = Date.now()
        await jest.advanceTimersByTimeAsync(60_000)
        expect(killedAt.map((at) => at - startedAt)).toEqual([25_000])
        watch.stop()
    })
})
