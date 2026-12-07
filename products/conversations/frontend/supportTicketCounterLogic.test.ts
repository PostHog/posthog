import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { sceneRenderedLogic } from 'lib/logic/sceneRenderedLogic'
import { onFirstSceneRendered } from 'lib/utils/bootTiming'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'

import { browserNotificationLogic } from './browserNotificationLogic'
import { playNotificationSound } from './playNotificationSound'
import { supportTicketCounterLogic } from './supportTicketCounterLogic'

jest.mock('lib/utils/bootTiming', () => ({ onFirstSceneRendered: jest.fn() }))
jest.mock('./playNotificationSound', () => ({ playNotificationSound: jest.fn(async () => true) }))

const setTabHidden = (hidden: boolean): void => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: hidden })
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: hidden ? 'hidden' : 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
}

// jsdom has no BroadcastChannel. This one delivers each message at once to the other open channels of the same name.
class FakeBroadcastChannel {
    static openChannels: FakeBroadcastChannel[] = []
    onmessage: ((event: MessageEvent) => void) | null = null

    constructor(readonly name: string) {
        FakeBroadcastChannel.openChannels.push(this)
    }

    postMessage(data: unknown): void {
        for (const channel of FakeBroadcastChannel.openChannels) {
            if (channel !== this && channel.name === this.name) {
                channel.onmessage?.({ data } as MessageEvent)
            }
        }
    }

    close(): void {
        FakeBroadcastChannel.openChannels = FakeBroadcastChannel.openChannels.filter((channel) => channel !== this)
    }
}

describe('supportTicketCounterLogic', () => {
    let logic: ReturnType<typeof supportTicketCounterLogic.build>
    let unreadCount: jest.SpyInstance
    let renderScene: () => void
    const team = { ...MOCK_DEFAULT_TEAM, conversations_enabled: true }

    beforeEach(() => {
        jest.useFakeTimers()
        Object.defineProperty(window, 'BroadcastChannel', { configurable: true, value: FakeBroadcastChannel })
        jest.mocked(onFirstSceneRendered).mockImplementation((listener) => {
            renderScene = listener
            return () => {}
        })
        initKeaTests(true, team)
        unreadCount = jest.spyOn(api.conversationsTickets, 'unreadCount').mockResolvedValue({ count: 3 })
        logic = supportTicketCounterLogic()
    })

    afterEach(() => {
        logic.unmount()
        setTabHidden(false)
        localStorage.clear()
        FakeBroadcastChannel.openChannels = []
        jest.useRealTimers()
        jest.restoreAllMocks()
    })

    it.each(['before', 'after'])('loads the count once when it mounts %s the first scene render', async (when) => {
        await expectLogic(logic, () => {
            sceneRenderedLogic.mount()
            if (when === 'after') {
                renderScene()
            }
            logic.mount()
            renderScene()
        })
            .toDispatchActions(['loadUnreadCount'])
            .toNotHaveDispatchedActions(['loadUnreadCount'])
        await jest.advanceTimersByTimeAsync(1)
        expect(unreadCount).toHaveBeenCalledTimes(1)
    })

    it('ignores unrelated team updates but refreshes when support is enabled again', async () => {
        logic.mount()
        renderScene()
        await jest.advanceTimersByTimeAsync(1)
        teamLogic.actions.loadCurrentTeamSuccess({ ...team, name: 'Updated name' })
        await jest.advanceTimersByTimeAsync(1)
        expect(unreadCount).toHaveBeenCalledTimes(1)
        expect(logic.values.unreadCount).toBe(3)

        teamLogic.actions.loadCurrentTeamSuccess({ ...team, conversations_enabled: false })
        await jest.advanceTimersByTimeAsync(1)
        expect(logic.values.unreadCount).toBe(0)
        await jest.advanceTimersByTimeAsync(60_000)
        expect(unreadCount).toHaveBeenCalledTimes(1)

        teamLogic.actions.loadCurrentTeamSuccess(team)
        await jest.advanceTimersByTimeAsync(1)
        expect(unreadCount).toHaveBeenCalledTimes(2)
    })

    it.each<{
        name: string
        soundEnabled?: boolean
        otherTabTurnedSoundOff?: boolean
        polls: (number | 'error')[]
        otherTabPlayedFor?: number
        otherTabPlayedAt?: number
        expectedSounds: number
    }>([
        { name: 'a new message', polls: [3, 4], expectedSounds: 1 },
        { name: 'messages on consecutive polls', polls: [3, 4, 5], expectedSounds: 2 },
        { name: 'a falling count', polls: [3, 2], expectedSounds: 0 },
        { name: 'a backlog after a failed first request', polls: ['error', 3], expectedSounds: 0 },
        { name: 'a message another tab already played', polls: [3, 4], otherTabPlayedFor: 4, expectedSounds: 0 },
        {
            name: 'a message after the window of a future-dated play from another tab',
            polls: [...Array(13).fill(3), 4],
            otherTabPlayedFor: 4,
            otherTabPlayedAt: Date.now() + 60 * 60 * 1000,
            expectedSounds: 1,
        },
        { name: 'a new message with sound off', soundEnabled: false, polls: [3, 4], expectedSounds: 0 },
        {
            name: 'a new message after another tab turned sound off',
            otherTabTurnedSoundOff: true,
            polls: [3, 4],
            expectedSounds: 0,
        },
    ])(
        'plays $expectedSounds sounds for $name',
        async ({
            soundEnabled = true,
            otherTabTurnedSoundOff = false,
            polls,
            otherTabPlayedFor,
            otherTabPlayedAt = Date.now(),
            expectedSounds,
        }) => {
            browserNotificationLogic.mount()
            browserNotificationLogic.actions.setSoundEnabled(soundEnabled)
            await jest.advanceTimersByTimeAsync(1)
            jest.mocked(playNotificationSound).mockClear()
            if (otherTabTurnedSoundOff) {
                const soundKey = Object.keys(localStorage).find((key) =>
                    key.startsWith('posthog-support-notification-sound-')
                )
                localStorage.removeItem(soundKey!)
                window.dispatchEvent(new StorageEvent('storage', { key: soundKey }))
            }
            if (otherTabPlayedFor !== undefined) {
                const [soundChannel] = FakeBroadcastChannel.openChannels
                new FakeBroadcastChannel(soundChannel.name).postMessage({
                    unreadCount: otherTabPlayedFor,
                    playedAt: otherTabPlayedAt,
                })
            }
            unreadCount.mockResolvedValue({ count: polls[polls.length - 1] })
            for (const poll of polls) {
                if (poll === 'error') {
                    unreadCount.mockRejectedValueOnce(new Error('unavailable'))
                } else {
                    unreadCount.mockResolvedValueOnce({ count: poll })
                }
            }

            logic.mount()
            renderScene()
            await jest.advanceTimersByTimeAsync(1)
            // An error doubles the wait before the next poll
            await jest.advanceTimersByTimeAsync(polls.length * 10_001)

            expect(logic.values.unreadCount).toBe(polls[polls.length - 1])
            expect(playNotificationSound).toHaveBeenCalledTimes(expectedSounds)
        }
    )

    it.each([
        { soundEnabled: 'before the first load', expectedLoads: 2 },
        { soundEnabled: 'after the first load', expectedLoads: 2 },
        { soundEnabled: 'never', expectedLoads: 1 },
    ])(
        'loads the count $expectedLoads times on a hidden tab with sound enabled $soundEnabled',
        async ({ soundEnabled, expectedLoads }) => {
            browserNotificationLogic.mount()
            if (soundEnabled === 'before the first load') {
                browserNotificationLogic.actions.setSoundEnabled(true)
            }
            logic.mount()
            renderScene()
            await jest.advanceTimersByTimeAsync(1)
            if (soundEnabled === 'after the first load') {
                browserNotificationLogic.actions.setSoundEnabled(true)
            }

            setTabHidden(true)
            await jest.advanceTimersByTimeAsync(5_001)
            expect(unreadCount).toHaveBeenCalledTimes(expectedLoads)
        }
    )
})
