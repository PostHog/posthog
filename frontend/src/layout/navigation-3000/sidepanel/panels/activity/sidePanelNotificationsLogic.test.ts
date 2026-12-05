import { expectLogic } from 'kea-test-utils'

import { lemonToast } from '@posthog/lemon-ui'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { InAppNotification } from '~/types'

import { connectToNotificationsSSE } from './notificationsSSE'
import { groupKey, NotificationGroup, sidePanelNotificationsLogic } from './sidePanelNotificationsLogic'

jest.mock('./notificationsSSE')

function makeNotification(overrides: Partial<InAppNotification> = {}): InAppNotification {
    return {
        id: 'n1',
        team_id: 1,
        notification_type: 'alert_firing',
        priority: 'normal',
        title: 't',
        body: '',
        resource_type: 'insight',
        resource_id: 'abc',
        source_url: '',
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

describe('groupKey', () => {
    it('combines all dimensions with day bucket', () => {
        const key = groupKey(makeNotification())
        expect(key).toContain('alert_firing')
        expect(key).toContain('user:42')
        expect(key).toContain('insight:abc')
    })

    it('treats missing resource fields as empty', () => {
        const key = groupKey(makeNotification({ resource_type: null, resource_id: '' }))
        expect(key).toContain('|:|')
    })

    it('different notification_type breaks the group', () => {
        const a = makeNotification({ notification_type: 'alert_firing' })
        const b = makeNotification({ notification_type: 'comment_mention' })
        expect(groupKey(a)).not.toEqual(groupKey(b))
    })

    it('different target_id breaks the group', () => {
        const a = makeNotification({ target_id: '42' })
        const b = makeNotification({ target_id: '43' })
        expect(groupKey(a)).not.toEqual(groupKey(b))
    })

    it('different resource_id breaks the group', () => {
        const a = makeNotification({ resource_id: 'abc' })
        const b = makeNotification({ resource_id: 'def' })
        expect(groupKey(a)).not.toEqual(groupKey(b))
    })
})

describe('sidePanelNotificationsLogic.groups selector', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('returns empty array when no notifications', () => {
        expect(logic.values.groups).toEqual([])
    })

    it('groups two events with identical dimensions on the same day', () => {
        const a = makeNotification({ id: 'a', created_at: '2026-05-07T12:00:00Z' })
        const b = makeNotification({ id: 'b', created_at: '2026-05-07T08:00:00Z' })
        logic.actions.setInAppNotifications([a, b], false)
        const groups = logic.values.groups
        expect(groups).toHaveLength(1)
        expect(groups[0].count).toBe(2)
        expect(groups[0].representative.id).toBe('a')
        expect(groups[0].children.map((c: InAppNotification) => c.id)).toEqual(['a', 'b'])
    })

    it('separates events with different group keys', () => {
        const a = makeNotification({ id: 'a', resource_id: 'x' })
        const b = makeNotification({ id: 'b', resource_id: 'y' })
        logic.actions.setInAppNotifications([a, b], false)
        const groups = logic.values.groups
        expect(groups).toHaveLength(2)
        expect(groups.every((g: NotificationGroup) => g.count === 1)).toBe(true)
    })

    it('sets has_unread true if any child unread', () => {
        const a = makeNotification({ id: 'a', read: true })
        const b = makeNotification({ id: 'b', read: false })
        logic.actions.setInAppNotifications([a, b], false)
        expect(logic.values.groups[0].has_unread).toBe(true)
    })

    it('sets has_unread false when every child read', () => {
        const a = makeNotification({ id: 'a', read: true })
        const b = makeNotification({ id: 'b', read: true })
        logic.actions.setInAppNotifications([a, b], false)
        expect(logic.values.groups[0].has_unread).toBe(false)
    })
})

describe('sidePanelNotificationsLogic.loadGroupChildren', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:tid/notifications/': () => [
                    200,
                    {
                        results: [makeNotification({ id: 'child-1' }), makeNotification({ id: 'child-2' })],
                        next: null,
                    },
                ],
            },
        })
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    it('marks the group full_children_loaded after fetch and clears it when the list is replaced', async () => {
        const seed = makeNotification({ id: 'child-1' })
        logic.actions.setInAppNotifications([seed], false)
        await expectLogic(logic, () => {
            logic.actions.loadGroupChildren(logic.values.groups[0])
        }).toDispatchActions(['markGroupChildrenLoaded'])
        expect(logic.values.groups[0].full_children_loaded).toBe(true)
        expect(logic.values.groups[0].count).toBe(2)

        logic.actions.setInAppNotifications([seed], false)
        expect(logic.values.groups[0].full_children_loaded).toBe(false)
    })

    it('toggleGroupExpanded flips state', () => {
        const seed = makeNotification({ id: 'a' })
        logic.actions.setInAppNotifications([seed], false)
        const key = logic.values.groups[0].group_key
        expect(logic.values.expandedGroupKeys.has(key)).toBe(false)
        logic.actions.toggleGroupExpanded(key)
        expect(logic.values.expandedGroupKeys.has(key)).toBe(true)
        logic.actions.toggleGroupExpanded(key)
        expect(logic.values.expandedGroupKeys.has(key)).toBe(false)
    })
})

describe('sidePanelNotificationsLogic.toggleGroupRead', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        useMocks({
            post: {
                '/api/projects/:tid/notifications/mark_read_bulk/': () => [200, { updated: 2 }],
                '/api/projects/:tid/notifications/mark_unread_bulk/': () => [200, { updated: 2 }],
            },
        })
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    it('marks all children read when group has unread', async () => {
        const a = makeNotification({ id: 'a', read: false })
        const b = makeNotification({ id: 'b', read: false })
        logic.actions.setInAppNotifications([a, b], false)
        const key = logic.values.groups[0].group_key
        logic.actions.markGroupChildrenLoaded(key)
        await logic.actions.toggleGroupRead(logic.values.groups[0])
        expect(logic.values.groups[0].has_unread).toBe(false)
    })

    it('marks all children unread when group fully read', async () => {
        const a = makeNotification({ id: 'a', read: true })
        const b = makeNotification({ id: 'b', read: true })
        logic.actions.setInAppNotifications([a, b], false)
        const key = logic.values.groups[0].group_key
        logic.actions.markGroupChildrenLoaded(key)
        await logic.actions.toggleGroupRead(logic.values.groups[0])
        expect(logic.values.groups[0].has_unread).toBe(true)
    })
})

describe('sidePanelNotificationsLogic.archive', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                // refreshInAppUnreadCount reconciles against the server after each archive.
                '/api/environments/:tid/notifications/unread_count/': () => [200, { count: 1 }],
            },
            post: {
                '/api/projects/:tid/notifications/:id/archive/': () => [200, { status: 'ok' }],
                '/api/projects/:tid/notifications/archive_bulk/': () => [200, { updated: 2 }],
                '/api/projects/:tid/notifications/archive_all/': () => [200, { updated: 2 }],
            },
        })
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    it('removes an archived notification and decrements unread count', async () => {
        const a = makeNotification({ id: 'a', read: false })
        const b = makeNotification({ id: 'b', resource_id: 'other' })
        logic.actions.setInAppNotifications([a, b], false)
        logic.actions.setInAppUnreadCount(2)
        await logic.actions.archiveNotification('a')
        expect(logic.values.inAppNotifications.map((n: InAppNotification) => n.id)).toEqual(['b'])
        expect(logic.values.inAppUnreadCount).toBe(1)
    })

    it('archiveAll removes every notification', async () => {
        const a = makeNotification({ id: 'a', resource_id: 'a' })
        const b = makeNotification({ id: 'b', resource_id: 'b' })
        logic.actions.setInAppNotifications([a, b], false)
        await logic.actions.archiveAll()
        expect(logic.values.inAppNotifications).toEqual([])
    })

    it('archiveAll resyncs the unread count from the server (server value wins)', async () => {
        // Optimistic decrement alone would land at 9, but the server is the source of truth.
        const a = makeNotification({ id: 'a', read: false })
        logic.actions.setInAppNotifications([a], false)
        logic.actions.setInAppUnreadCount(10)
        await expectLogic(logic, () => {
            logic.actions.archiveAll()
        }).toDispatchActions(['archiveAll', 'refreshInAppUnreadCount', 'setInAppUnreadCount'])
        expect(logic.values.inAppUnreadCount).toBe(1)
    })
})

describe('sidePanelNotificationsLogic.unreadCount', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    afterEach(() => logic.unmount())

    it.each([
        { mode: 'real-time', realTime: true, legacyRequests: 0 },
        { mode: 'legacy', realTime: false, legacyRequests: 1 },
    ])('requests legacy notifications $legacyRequests times in $mode mode', async ({ realTime, legacyRequests }) => {
        let requests = 0
        useMocks({
            get: {
                '/api/projects/:tid/my_notifications': () => {
                    requests += 1
                    return [200, { results: [], last_read: null }]
                },
            },
        })
        initKeaTests()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.REAL_TIME_NOTIFICATIONS]: realTime })
        logic = sidePanelNotificationsLogic()
        logic.mount()

        expect(logic.values.unreadCount).toBe(0)
        await expectLogic(logic).toDispatchActions(['loadImportantChangesSuccess'])

        expect(requests).toBe(legacyRequests)
    })
})

describe('sidePanelNotificationsLogic.resume', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>
    let serverNotifications: InAppNotification[]
    let deliver: (notification: InAppNotification) => void
    let open: () => void
    let holdListRequests: boolean
    let heldResponses: (() => void)[]
    let heldResponseWaiters: ((release: () => void) => void)[]

    const setHidden = (hidden: boolean): void => {
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
        document.dispatchEvent(new Event('visibilitychange'))
    }
    const makeNotifications = (prefix: string, count: number): InAppNotification[] =>
        Array.from({ length: count }, (_, i) => makeNotification({ id: `${prefix}-${i}` }))
    const loadedIds = (): string[] => logic.values.inAppNotifications.map((n: InAppNotification) => n.id)
    const nextHeldRequest = (): Promise<() => void> =>
        new Promise((resolve) => {
            const release = heldResponses.shift()
            if (release) {
                resolve(release)
            } else {
                heldResponseWaiters.push(resolve)
            }
        })

    beforeEach(() => {
        jest.mocked(connectToNotificationsSSE).mockImplementation((_url, _token, signal, onNotification, hooks) => {
            deliver = onNotification
            open = () => hooks?.onOpen?.()
            return new Promise((_, reject) =>
                signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
            )
        })
        holdListRequests = false
        heldResponses = []
        heldResponseWaiters = []
        useMocks({
            get: {
                '/api/projects/:tid/notifications/': async (req) => {
                    const params = new URL(req.request.url).searchParams
                    const offset = Number(params.get('offset') ?? 0)
                    const limit = Number(params.get('limit'))
                    const body = {
                        results: serverNotifications.slice(offset, offset + limit),
                        next: offset + limit < serverNotifications.length ? 'next' : null,
                    }
                    if (holdListRequests) {
                        await new Promise<void>((release) => {
                            const waiter = heldResponseWaiters.shift()
                            if (waiter) {
                                waiter(release)
                            } else {
                                heldResponses.push(release)
                            }
                        })
                    }
                    return [200, body]
                },
                '/api/projects/:tid/notifications/unread_count/': () => [
                    200,
                    { count: serverNotifications.filter((n) => !n.read).length },
                ],
            },
            post: {
                '/api/projects/:tid/notifications/:id/archive/': (req) => {
                    serverNotifications = serverNotifications.filter((n) => n.id !== req.params.id)
                    return [200, {}]
                },
                '/api/projects/:tid/notifications/:id/mark_read/': [200, {}],
            },
        })
        initKeaTests()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.REAL_TIME_NOTIFICATIONS]: true })
        logic = sidePanelNotificationsLogic()
    })

    afterEach(() => {
        logic.unmount()
        setHidden(false)
    })

    it.each([
        ['visible', false],
        ['hidden', true],
    ])(
        'adds notifications created while the tab was hidden or before the stream opened under one the stream delivers meanwhile (mounted %s)',
        async (_, mountHidden) => {
            const loaded = makeNotifications('old', 31)
            serverNotifications = loaded
            setHidden(mountHidden)
            logic.mount()
            await expectLogic(logic, () => logic.actions.loadInitialNotifications()).toFinishAllListeners()
            await expectLogic(logic, () => logic.actions.loadMoreNotifications()).toFinishAllListeners()

            setHidden(true)
            const missed = makeNotification({ id: 'missed', created_at: '2026-05-07T13:00:00Z' })
            const live = makeNotification({ id: 'live', created_at: '2026-05-07T14:00:00Z' })
            serverNotifications = [missed, ...loaded]
            setHidden(false)
            await expectLogic(logic).toFinishAllListeners()
            expect({ first: loadedIds()[0], unread: logic.values.inAppUnreadCount }).toEqual({
                first: 'missed',
                unread: 32,
            })
            const beforeOpen = makeNotification({ id: 'before-open', created_at: '2026-05-07T13:30:00Z' })
            serverNotifications = [beforeOpen, ...serverNotifications]
            open()
            const raced = makeNotification({ id: 'raced', priority: 'critical', created_at: '2026-05-07T13:45:00Z' })
            serverNotifications = [raced, ...serverNotifications]
            deliver(live)
            serverNotifications = [live, ...serverNotifications]
            await expectLogic(logic).toFinishAllListeners()
            const expected = {
                ids: ['live', 'raced', 'before-open', 'missed', ...loaded.map((n) => n.id)],
                unread: 35,
            }
            expect({ ids: loadedIds(), unread: logic.values.inAppUnreadCount }).toEqual(expected)
            expect(logic.values.mainListOffset).toBe(31)

            const toast = jest.spyOn(lemonToast, 'info')
            deliver(raced)
            expect({ ids: loadedIds(), unread: logic.values.inAppUnreadCount }).toEqual(expected)
            expect(toast).toHaveBeenCalledWith(
                expect.anything(),
                expect.objectContaining({ toastId: 'notification-raced' })
            )
        }
    )

    it('keeps a notification archived while the catch-up request is in flight out of the list', async () => {
        const loaded = makeNotifications('old', 2)
        serverNotifications = loaded
        logic.mount()
        await expectLogic(logic, () => logic.actions.loadInitialNotifications()).toFinishAllListeners()

        setHidden(true)
        serverNotifications = [makeNotification({ id: 'missed', created_at: '2026-05-07T13:00:00Z' }), ...loaded]
        holdListRequests = true
        setHidden(false)
        const releaseCatchUp = await nextHeldRequest()
        logic.actions.archiveNotification('old-0')
        releaseCatchUp()
        await expectLogic(logic).toFinishAllListeners()

        expect({ ids: loadedIds(), unread: logic.values.inAppUnreadCount }).toEqual({
            ids: ['missed', 'old-1'],
            unread: 2,
        })
    })

    it.each([
        ['no load more is in flight', null],
        ['a load more lands before it', 'appendInAppNotifications'],
        ['a load more lands after it', 'setInAppNotifications'],
    ])(
        'replaces the list when more than a page arrived while hidden, and keeps only what the stream delivers meanwhile when %s',
        async (_, firstLanding) => {
            serverNotifications = makeNotifications('old', 61)
            logic.mount()
            await expectLogic(logic, () => logic.actions.loadInitialNotifications()).toFinishAllListeners()

            holdListRequests = true
            if (firstLanding) {
                logic.actions.loadMoreNotifications()
            }
            const releaseLoadMore = firstLanding ? await nextHeldRequest() : null
            setHidden(true)
            const missed = Array.from({ length: 31 }, (_, i) =>
                makeNotification({ id: `new-${i}`, created_at: '2026-05-07T13:00:00Z' })
            )
            serverNotifications = [...missed, ...serverNotifications]
            setHidden(false)
            deliver(missed[0])
            deliver(makeNotification({ id: 'live', created_at: '2026-05-07T14:00:00Z' }))
            const releaseCatchUp = await nextHeldRequest()
            logic.actions.markAsRead(missed[0].id)
            const [releaseFirst, releaseSecond] =
                firstLanding === 'appendInAppNotifications'
                    ? [releaseLoadMore, releaseCatchUp]
                    : [releaseCatchUp, releaseLoadMore]
            await expectLogic(logic, () => releaseFirst?.()).toDispatchActions([
                firstLanding ?? 'setInAppNotifications',
            ])
            releaseSecond?.()
            await expectLogic(logic).toFinishAllListeners()

            expect({
                ids: loadedIds(),
                offset: logic.values.mainListOffset,
                hasMore: logic.values.hasMoreNotifications,
                isLoadingMore: logic.values.isLoadingMore,
                readIds: logic.values.inAppNotifications.filter((n: InAppNotification) => n.read).map((n) => n.id),
            }).toEqual({
                ids: ['live', ...missed.slice(0, 30).map((n) => n.id)],
                offset: 30,
                hasMore: true,
                isLoadingMore: false,
                readIds: [missed[0].id],
            })
        }
    )
})

describe('sidePanelNotificationsLogic.mainListOffset', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    it('resets to notifications.length on setInAppNotifications', () => {
        const seed = Array.from({ length: 20 }, (_, i) => makeNotification({ id: `n${i}` }))
        logic.actions.setInAppNotifications(seed, true)
        expect(logic.values.mainListOffset).toBe(20)
    })

    it('is not bumped by appendInAppNotifications (group-children path)', () => {
        const seed = Array.from({ length: 20 }, (_, i) => makeNotification({ id: `n${i}` }))
        logic.actions.setInAppNotifications(seed, true)
        const children = [makeNotification({ id: 'child-1' }), makeNotification({ id: 'child-2' })]
        logic.actions.appendInAppNotifications(children, true)
        expect(logic.values.mainListOffset).toBe(20)
    })

    it('bumps by the returned page size on loadMoreNotificationsSuccess', () => {
        const seed = Array.from({ length: 20 }, (_, i) => makeNotification({ id: `n${i}` }))
        logic.actions.setInAppNotifications(seed, true)
        logic.actions.loadMoreNotificationsSuccess(20)
        expect(logic.values.mainListOffset).toBe(40)
    })
})

describe('sidePanelNotificationsLogic.manuallyToggledIds', () => {
    let logic: ReturnType<typeof sidePanelNotificationsLogic.build>

    beforeEach(() => {
        useMocks({
            post: {
                '/api/projects/:tid/notifications/:id/mark_read/': () => [200, { status: 'ok' }],
                '/api/projects/:tid/notifications/:id/mark_unread/': () => [200, { status: 'ok' }],
                '/api/projects/:tid/notifications/mark_all_read/': () => [200, { updated: 0 }],
            },
        })
        initKeaTests()
        logic = sidePanelNotificationsLogic()
        logic.mount()
    })

    afterEach(() => logic.unmount())

    // Guards bug fix: without this set, auto-mark-on-view would re-read a notification the user
    // just manually toggled unread.
    it('records ids the user manually toggles so auto-mark can skip them', () => {
        logic.actions.toggleRead('a')
        logic.actions.toggleRead('b')
        expect(logic.values.manuallyToggledIds).toEqual(new Set(['a', 'b']))
    })

    it('clears the set when everything is marked read', () => {
        logic.actions.toggleRead('a')
        logic.actions.markAllAsRead()
        expect(logic.values.manuallyToggledIds.size).toBe(0)
    })
})
