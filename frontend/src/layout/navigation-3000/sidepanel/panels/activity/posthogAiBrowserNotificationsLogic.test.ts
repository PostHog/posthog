import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { userLogic } from 'scenes/userLogic'

import { initKeaTests } from '~/test/init'
import { InAppNotification, UserType } from '~/types'

import {
    POSTHOG_AI_ATTENTION_NOTIFICATION_TYPE,
    browserNotificationsOptInKey,
    posthogAiBrowserNotificationsLogic,
} from './posthogAiBrowserNotificationsLogic'

class FakeNotification {
    static permission: NotificationPermission = 'default'
    static nextRequestResult: NotificationPermission = 'granted'
    static shown: FakeNotification[] = []
    static requestPermission = async (): Promise<NotificationPermission> => {
        FakeNotification.permission = FakeNotification.nextRequestResult
        return FakeNotification.permission
    }

    onclick: (() => void) | null = null
    closed = false

    constructor(
        public title: string,
        public options: NotificationOptions
    ) {
        FakeNotification.shown.push(this)
    }

    close(): void {
        this.closed = true
    }
}

// Each entry is a tab waiting for the lock. Granting it makes that tab the leader.
let waitingForLock: (() => void)[] = []

function grantLockToWaitingTab(): void {
    waitingForLock.shift()?.()
}

function makeNotification(overrides: Partial<InAppNotification> = {}): InAppNotification {
    return {
        id: 'notification-1',
        team_id: 1,
        notification_type: POSTHOG_AI_ATTENTION_NOTIFICATION_TYPE,
        priority: 'normal',
        title: 'PostHog',
        body: 'PostHog AI finished your chat',
        resource_type: 'task',
        resource_id: 'task-1',
        source_url: '/project/1/ai?task=task-1',
        source_type: null,
        source_id: null,
        metadata: null,
        target_type: 'user',
        target_id: '42',
        created_at: '2026-05-07T12:00:00Z',
        read: false,
        read_at: null,
        ...overrides,
    }
}

describe('posthogAiBrowserNotificationsLogic', () => {
    let logic: ReturnType<typeof posthogAiBrowserNotificationsLogic.build>
    let captureSpy: jest.SpyInstance

    const loginAs = (uuid: string): void => {
        userLogic.actions.loadUserSuccess({ ...userLogic.values.user, uuid } as UserType)
    }

    const enableFlags = (): void => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.REAL_TIME_NOTIFICATIONS]: true,
            [FEATURE_FLAGS.POSTHOG_AI_ATTENTION_NOTIFICATIONS]: true,
        })
    }

    const optInAsLeader = async (): Promise<void> => {
        FakeNotification.nextRequestResult = 'granted'
        await expectLogic(logic, () => logic.actions.enableBrowserNotifications()).toFinishAllListeners()
        grantLockToWaitingTab()
        await expectLogic(logic).toMatchValues({ isLeader: true })
    }

    beforeEach(() => {
        FakeNotification.permission = 'default'
        FakeNotification.shown = []
        ;(globalThis as any).Notification = FakeNotification
        waitingForLock = []
        Object.defineProperty(navigator, 'locks', {
            configurable: true,
            value: {
                request: (_name: string, _options: LockOptions, callback: () => Promise<void>) =>
                    new Promise((resolve) => waitingForLock.push(() => resolve(callback()))),
            },
        })
        window.localStorage.clear()
        captureSpy = jest.spyOn(posthog, 'capture')

        initKeaTests()
        loginAs('user-a')
        enableFlags()
        logic = posthogAiBrowserNotificationsLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        captureSpy.mockRestore()
        delete (globalThis as any).Notification
        delete (navigator as any).locks
    })

    it('shows the leader a browser notification tagged with the task, and captures it', async () => {
        await optInAsLeader()

        logic.actions.notificationArrived(makeNotification())

        expect(FakeNotification.shown).toHaveLength(1)
        expect(FakeNotification.shown[0]).toMatchObject({
            title: 'PostHog',
            options: { body: 'PostHog AI finished your chat', tag: 'task-1' },
        })
        expect(captureSpy).toHaveBeenCalledWith('posthog_ai notification shown', {
            notification_id: 'notification-1',
        })
    })

    it.each([
        [
            'a tab that is not the leader',
            async () => {
                FakeNotification.nextRequestResult = 'granted'
                await expectLogic(logic, () => logic.actions.enableBrowserNotifications()).toFinishAllListeners()
            },
            makeNotification(),
        ],
        [
            'a user who did not opt in',
            async () => {
                FakeNotification.permission = 'granted'
                logic.actions.setPermission('granted')
                grantLockToWaitingTab()
            },
            makeNotification(),
        ],
        [
            'a browser where permission was denied',
            async () => {
                FakeNotification.nextRequestResult = 'denied'
                await expectLogic(logic, () => logic.actions.enableBrowserNotifications()).toFinishAllListeners()
                grantLockToWaitingTab()
            },
            makeNotification(),
        ],
        ['another notification type', optInAsLeader, makeNotification({ notification_type: 'alert_firing' })],
    ])('shows nothing for %s', async (_, setUp, notification) => {
        await setUp()

        logic.actions.notificationArrived(notification)

        expect(FakeNotification.shown).toHaveLength(0)
    })

    it('does not throw or capture a shown event when the browser refuses to construct a notification', async () => {
        await optInAsLeader()
        ;(globalThis as any).Notification = class {
            constructor() {
                throw new TypeError('Illegal constructor')
            }
        }

        expect(() => logic.actions.notificationArrived(makeNotification())).not.toThrow()

        expect(captureSpy).not.toHaveBeenCalledWith('posthog_ai notification shown', expect.anything())
    })

    it('focuses the tab and opens the chat when the notification is clicked', async () => {
        const focusSpy = jest.spyOn(window, 'focus').mockImplementation(() => {})
        await optInAsLeader()
        logic.actions.notificationArrived(makeNotification())

        FakeNotification.shown[0].onclick?.()

        expect(focusSpy).toHaveBeenCalled()
        expect(router.values.location.pathname).toEqual('/project/1/ai')
        expect(router.values.searchParams).toEqual({ task: 'task-1' })
        expect(FakeNotification.shown[0].closed).toBe(true)
        expect(captureSpy).toHaveBeenCalledWith('posthog_ai notification clicked', {
            notification_id: 'notification-1',
        })
        focusSpy.mockRestore()
    })

    it('keeps the stream open while hidden only for the opted-in leader', async () => {
        FakeNotification.nextRequestResult = 'granted'
        await expectLogic(logic, () => logic.actions.enableBrowserNotifications())
            .toFinishAllListeners()
            .toMatchValues({ browserNotificationsActive: true, isLeader: false, keepStreamOpenWhileHidden: false })

        await expectLogic(logic, () => grantLockToWaitingTab())
            .toDispatchActions([logic.actionCreators.streamKeepAliveChanged(true)])
            .toMatchValues({ keepStreamOpenWhileHidden: true })

        await expectLogic(logic, () => logic.actions.disableBrowserNotifications()).toDispatchActions([
            logic.actionCreators.streamKeepAliveChanged(false),
        ])
        expect(logic.values).toMatchObject({ isLeader: false, keepStreamOpenWhileHidden: false })
    })

    it('stores the opt-in per user, after the browser grants permission', async () => {
        FakeNotification.nextRequestResult = 'granted'
        await expectLogic(logic, () => logic.actions.enableBrowserNotifications()).toFinishAllListeners()

        expect(logic.values.browserNotificationsActive).toBe(true)
        expect(window.localStorage.getItem(browserNotificationsOptInKey('user-a'))).toEqual('true')
        expect(captureSpy).toHaveBeenCalledWith('posthog_ai notifications toggled', {
            setting: 'browser',
            enabled: true,
        })

        loginAs('user-b')
        expect(logic.values.browserNotificationsActive).toBe(false)
    })

    it('stays off when the browser denies permission', async () => {
        FakeNotification.nextRequestResult = 'denied'
        await expectLogic(logic, () => logic.actions.enableBrowserNotifications()).toFinishAllListeners()

        expect(logic.values).toMatchObject({ browserNotificationsActive: false, permission: 'denied' })
        expect(window.localStorage.getItem(browserNotificationsOptInKey('user-a'))).toBeNull()
    })

    it('shows the setting as off when a stored opt-in no longer has permission', async () => {
        window.localStorage.setItem(browserNotificationsOptInKey('user-a'), 'true')
        FakeNotification.permission = 'denied'
        logic.unmount()
        logic.mount()

        expect(logic.values).toMatchObject({ optedIn: true, permission: 'denied', browserNotificationsActive: false })
    })
})
