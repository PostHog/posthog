import { expectLogic } from 'kea-test-utils'

import { miniFiltersLogic } from 'scenes/session-recordings/player/inspector/miniFiltersLogic'
import { sessionRecordingEventUsageLogic } from 'scenes/session-recordings/sessionRecordingEventUsageLogic'

import { initKeaTests } from '~/test/init'

describe('miniFiltersLogic', () => {
    let logic: ReturnType<typeof miniFiltersLogic.build>
    let eventLogic: ReturnType<typeof sessionRecordingEventUsageLogic.build>

    beforeEach(() => {
        initKeaTests()
        eventLogic = sessionRecordingEventUsageLogic()
        eventLogic.mount()
        logic = miniFiltersLogic()
        logic.mount()
    })
    describe('initialState', () => {
        it('sets default values', () => {
            expectLogic(logic).toMatchValues({
                showOnlyMatching: false,
                selectedMiniFilters: [
                    'events-posthog',
                    'events-custom',
                    'events-pageview',
                    'events-autocapture',
                    'events-exceptions',
                    'events-mcp',
                    'console-info',
                    'console-warn',
                    'console-error',
                    'comment',
                    'logs-info',
                    'logs-warn',
                    'logs-error',
                ],
            })
        })
    })

    describe('setShowOnlyMatching', () => {
        it('start as false', async () => {
            await expectLogic(logic).toMatchValues({
                showOnlyMatching: false,
            })
        })
        it('happy case', async () => {
            await expectLogic(logic, () => {
                logic.actions.setShowOnlyMatching(true)
            })
                .toDispatchActions(['setShowOnlyMatching'])
                .toMatchValues({
                    showOnlyMatching: true,
                })
        })
    })

    describe('miniFilters', () => {
        afterEach(() => {
            localStorage.clear()
        })

        it('can unselect', async () => {
            await expectLogic(logic, () => {
                logic.actions.setMiniFilter('events-posthog', false)
            }).toMatchValues({
                selectedMiniFilters: [
                    'events-custom',
                    'events-pageview',
                    'events-autocapture',
                    'events-exceptions',
                    'events-mcp',
                    'console-info',
                    'console-warn',
                    'console-error',
                    'comment',
                    'logs-info',
                    'logs-warn',
                    'logs-error',
                ],
            })
        })

        it.each([
            { posthogEnabled: true, alreadyBackfilled: false, expected: true },
            { posthogEnabled: false, alreadyBackfilled: false, expected: false },
            { posthogEnabled: true, alreadyBackfilled: true, expected: false },
        ])('backfills the MCP filter on mount: %o', ({ posthogEnabled, alreadyBackfilled, expected }) => {
            logic.actions.setMiniFilter('events-mcp', false)
            logic.actions.setMiniFilter('events-posthog', posthogEnabled)
            if (!alreadyBackfilled) {
                const markerKey = Object.keys(localStorage).find((key) => key.includes('mcpMiniFilterBackfilled'))
                localStorage.removeItem(markerKey!)
            }
            logic.unmount()

            initKeaTests()
            logic = miniFiltersLogic()
            logic.mount()

            expect(logic.values.selectedMiniFilters.includes('events-mcp')).toBe(expected)
        })
    })
})
