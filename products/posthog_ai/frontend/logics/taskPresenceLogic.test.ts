import { initKeaTests } from '~/test/init'

import { PRESENCE_BEACON_INTERVAL_MS, resetTabDeviceIdForTests, taskPresenceLogic } from './taskPresenceLogic'

type SentRequest = { method: string; url: string; deviceId: string }

describe('taskPresenceLogic', () => {
    let sent: SentRequest[]
    let hidden: boolean
    const originalFetch = global.fetch

    const setHidden = (value: boolean): void => {
        hidden = value
        document.dispatchEvent(new Event('visibilitychange'))
    }

    const requests = (method: string): string[] =>
        sent.filter((request) => request.method === method).map((request) => request.deviceId)

    beforeEach(() => {
        jest.useFakeTimers()
        sent = []
        hidden = false
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
        Object.defineProperty(document, 'visibilityState', {
            configurable: true,
            get: () => (hidden ? 'hidden' : 'visible'),
        })
        global.fetch = jest.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
            const url = String(input)
            if (url.includes('/presence/')) {
                sent.push({
                    method: init?.method ?? 'GET',
                    url,
                    deviceId: JSON.parse(String(init?.body)).device_id,
                })
            }
            return new Response(null, { status: 204 })
        }) as typeof fetch
        resetTabDeviceIdForTests()
        initKeaTests()
    })

    afterEach(() => {
        global.fetch = originalFetch
        jest.useRealTimers()
    })

    it('beacons while visible and leaves when hidden or unmounted', () => {
        const logic = taskPresenceLogic({ taskId: 'task-1' })
        logic.mount()
        const [deviceId] = requests('POST')
        expect(sent).toEqual([{ method: 'POST', url: expect.stringContaining('/tasks/task-1/presence/'), deviceId }])

        jest.advanceTimersByTime(PRESENCE_BEACON_INTERVAL_MS)
        expect(requests('POST')).toEqual([deviceId, deviceId])

        setHidden(true)
        expect(requests('DELETE')).toEqual([deviceId])
        jest.advanceTimersByTime(PRESENCE_BEACON_INTERVAL_MS * 3)
        expect(requests('POST')).toHaveLength(2)

        setHidden(false)
        expect(requests('POST')).toEqual([deviceId, deviceId, deviceId])

        logic.unmount()
        expect(requests('DELETE')).toEqual([deviceId, deviceId])
    })

    it('gives each tab its own ID, and a tab only deletes its own row', () => {
        const firstTab = taskPresenceLogic({ taskId: 'task-1', deviceId: 'tab-a' })
        const secondTab = taskPresenceLogic({ taskId: 'task-1', deviceId: 'tab-b' })
        firstTab.mount()
        secondTab.mount()

        firstTab.unmount()

        expect(requests('POST')).toEqual(['tab-a', 'tab-b'])
        expect(requests('DELETE')).toEqual(['tab-a'])
        secondTab.unmount()
    })

    it('generates a new tab ID on each page load', () => {
        taskPresenceLogic({ taskId: 'task-1' }).mount()
        resetTabDeviceIdForTests()
        taskPresenceLogic({ taskId: 'task-2' }).mount()

        const [first, second] = requests('POST')
        expect(first).not.toEqual(second)
    })
})
