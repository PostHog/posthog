import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'
import { ReplayTabs } from '~/types'

import { sessionRecordingEventUsageLogic } from '../sessionRecordingEventUsageLogic'
import { playerSettingsLogic } from './playerSettingsLogic'

describe('playerSettingsLogic', () => {
    let logic: ReturnType<typeof playerSettingsLogic.build>
    let eventLogic: ReturnType<typeof sessionRecordingEventUsageLogic.build>

    beforeEach(() => {
        localStorage.clear()
        initKeaTests()
        eventLogic = sessionRecordingEventUsageLogic()
        eventLogic.mount()
        logic = playerSettingsLogic()
        logic.mount()
    })
    describe('initialState', () => {
        it('sets default values', () => {
            expectLogic(logic).toMatchValues({
                speed: 1,
                skipInactivitySetting: true,
            })
        })
    })
    describe('URL handling', () => {
        const home = urls.replay(ReplayTabs.Home)
        const classicLayout = (): void => logic.actions.setPreferClassicReplayLayout(true)
        const flagsReceived = (): void => featureFlagLogic.actions.setFeatureFlags([], {})
        const openLink = (path: string, searchParams = {}, hashParams = {}): void => {
            logic.unmount()
            router.actions.push(path, searchParams, hashParams)
            logic.mount()
        }

        beforeEach(() => {
            featureFlagLogic.mount()
        })

        it.each([
            ['search', { inspectorSideBar: true }, {}],
            ['hash', {}, { inspectorSideBar: true }],
        ])('an old inspectorSideBar %s link opens Debug once', (_, searchParams, hashParams) => {
            flagsReceived()
            openLink(home, searchParams, hashParams)
            expect(logic.values.debugMode).toBe(true)

            logic.actions.setDebugMode(false)
            expect(router.values.searchParams.inspectorSideBar).toBeUndefined()
            expect(router.values.hashParams.inspectorSideBar).toBeUndefined()

            router.actions.push(home, router.values.searchParams, router.values.hashParams)
            expect(logic.values.debugMode).toBe(false)
        })

        it.each([
            ['Debug under the watch layout', false, true, false],
            ['the sidebar under the classic layout', true, false, true],
        ])('an old inspectorSideBar link waits for the flags, then opens %s', (_, classic, debug, sidebar) => {
            openLink(home, { inspectorSideBar: true })
            if (classic) {
                classicLayout()
            }
            expect(logic.values.debugMode).toBe(false)
            expect(logic.values.sidebarOpen).toBe(false)
            flagsReceived()
            expect(logic.values.debugMode).toBe(debug)
            expect(logic.values.sidebarOpen).toBe(sidebar)
        })

        it('an old inspectorSideBar link under the watch layout leaves the sidebar preference alone', () => {
            flagsReceived()
            openLink(home, { inspectorSideBar: true })
            expect(logic.values.debugMode).toBe(true)
            expect(logic.values.userPreferenceSidebarOpen).toBe(false)
        })

        it('an inspectorSideBar link leaves Debug off in the classic layout', () => {
            flagsReceived()
            openLink(home)
            classicLayout()
            router.actions.push(home, { inspectorSideBar: true })
            expect(logic.values.sidebarOpen).toBe(true)
            expect(logic.values.debugMode).toBe(false)
        })

        it('an old inspectorSideBar link to another page leaves Debug off', () => {
            flagsReceived()
            openLink(urls.replaySingle('1'), { inspectorSideBar: true })
            expect(logic.values.sidebarOpen).toBe(true)
            expect(logic.values.debugMode).toBe(false)
        })

        it('opening the classic sidebar leaves Debug off', () => {
            flagsReceived()
            openLink(home)
            logic.actions.setSidebarOpen(true)
            expect(router.values.searchParams.inspectorSideBar).toBe(true)
            expect(logic.values.debugMode).toBe(false)
        })

        it('the classic sidebar param carried onto the next recording leaves Debug off', () => {
            flagsReceived()
            openLink(home)
            classicLayout()
            logic.actions.setSidebarOpen(true)
            logic.actions.setPreferClassicReplayLayout(false)
            router.actions.push(home, { ...router.values.searchParams, sessionRecordingId: '2' })
            expect(logic.values.debugMode).toBe(false)
        })
    })
    describe('setSpeed', () => {
        it('sets the speed', () => {
            expectLogic(logic, () => {
                logic.actions.setSpeed(4)
            }).toMatchValues({ speed: 4 })
        })
    })
    describe('setSkipInactivitySetting', () => {
        it('sets the skip inactivity setting', () => {
            expectLogic(logic, () => {
                logic.actions.setSkipInactivitySetting(false)
            }).toMatchValues({ skipInactivitySetting: false })
        })
    })

    describe('layout event property', () => {
        it('tags the session with the layout on mount and when the layout changes', () => {
            expect(posthog.register_for_session).toHaveBeenLastCalledWith({ replay_layout: 'compact' })

            logic.actions.setPreferClassicReplayLayout(true)
            expect(posthog.register_for_session).toHaveBeenLastCalledWith({ replay_layout: 'classic' })
        })
    })

    describe('overview hint', () => {
        type Logic = ReturnType<typeof playerSettingsLogic.build>
        beforeEach(() => {
            featureFlagLogic.mount()
        })

        it.each<[string, ((l: Logic) => void)[], boolean]>([
            ['waits for the dev mode hint to be dismissed', [], false],
            ['shows once the dev mode hint is dismissed', [(l) => l.actions.dismissDebugHint()], true],
            ['shows once dev mode has been turned on', [(l) => l.actions.setDebugMode(true)], true],
            [
                'hides once dismissed',
                [(l) => l.actions.dismissDebugHint(), (l) => l.actions.dismissOverviewHint()],
                false,
            ],
        ])('%s', (_, steps, shown) => {
            steps.forEach((step) => step(logic))
            expect(logic.values.overviewHintShown).toBe(shown)
        })

        it('stays hidden in the classic layout', () => {
            logic.actions.setPreferClassicReplayLayout(true)
            logic.actions.dismissDebugHint()
            expect(logic.values.overviewHintShown).toBe(false)
        })
    })
})
