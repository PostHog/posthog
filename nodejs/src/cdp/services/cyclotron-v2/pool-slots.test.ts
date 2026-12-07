import { PoolSlots } from './pool-slots'

describe('PoolSlots', () => {
    beforeEach(() => {
        jest.useFakeTimers()
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    it('refuses a waiter once its wait runs out, and gives the next release to a fresh waiter', async () => {
        const slots = new PoolSlots(1)
        const release = await slots.acquire(0)

        const refused = slots.acquire(100)
        await jest.advanceTimersByTimeAsync(100)
        release!()

        expect(await refused).toBeNull()
        expect(await slots.acquire(0)).not.toBeNull()
    })

    it('hands a released slot to the next waiter once, however often it is released', async () => {
        const slots = new PoolSlots(1)
        const release = await slots.acquire(0)

        const waiting = slots.acquire(100)
        release!()
        release!()
        const granted = await waiting
        const third = slots.acquire(100)
        await jest.advanceTimersByTimeAsync(100)

        expect(granted).not.toBeNull()
        expect(await third).toBeNull()
        granted!()
        expect(await slots.acquire(0)).not.toBeNull()
    })
})
