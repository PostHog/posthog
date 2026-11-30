import { act, fireEvent, render, RenderResult, screen } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { UserType } from '~/types'

import { adventCalendarLogic } from './adventCalendarLogic'
import { AdventCalendarScene } from './AdventCalendarScene'
import { ADVENT_FLOW_OPENING_MS } from './flow/AdventFlowStage'

const UUID = '0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01'
const FLAG = FEATURE_FLAGS.WORKFLOWS_ADVENT_CALENDAR

describe('AdventCalendarScene', () => {
    let capture: jest.SpyInstance
    let measure: jest.SpyInstance
    let scene: RenderResult | null

    async function renderScene(isFlagOn: boolean): Promise<void> {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags(isFlagOn ? [FLAG] : [], isFlagOn ? { [FLAG]: true } : {})
        scene = render(<AdventCalendarScene />)
        await act(async () => {
            await jest.advanceTimersByTimeAsync(100)
        })
    }

    const stage = (): Element | null => document.querySelector('[data-attr="advent-stage"]')
    const share = (): string | null =>
        document.querySelector('[data-attr="advent-share"]')?.getAttribute('aria-disabled') ?? null

    beforeEach(async () => {
        jest.useFakeTimers({ now: new Date(2026, 11, 3, 9, 0), advanceTimers: true })
        window.localStorage.clear()
        window.localStorage.setItem(
            'workflows-advent-calendar-progress',
            JSON.stringify({ [UUID]: { opened: [1, 2], answers: { 2: 'tim' } } })
        )
        jest.spyOn(window, 'matchMedia').mockReturnValue({ matches: false } as MediaQueryList)
        capture = jest.spyOn(posthog, 'capture').mockImplementation()
        measure = jest
            .spyOn(HTMLElement.prototype, 'getBoundingClientRect')
            .mockReturnValue({ width: 1200, height: 830 } as DOMRect)
        initKeaTests()
        useMocks({
            get: { '/api/projects/:team_id/workflow_advent_calendar/results/': { questions: [], ticket_days: [] } },
            post: {
                '/api/projects/:team_id/workflow_advent_calendar/open/': async ({ request }) => {
                    const { day } = (await request.json()) as { day: number }
                    return [200, { day, opened_at: new Date().toISOString(), ticket_days: [day] }]
                },
            },
        })
        await expectLogic(userLogic).toFinishAllListeners()
        userLogic.actions.loadUserSuccess({ ...userLogic.values.user, uuid: UUID } as UserType)
        scene = null
    })

    afterEach(() => {
        scene?.unmount()
        adventCalendarLogic.findMounted()?.unmount()
        measure.mockRestore()
        capture.mockRestore()
        jest.restoreAllMocks()
        jest.useRealTimers()
    })

    it.each([
        ['on', true, [true, true, true, 'false', true, false]],
        ['off', false, [false, false, false, null, false, true]],
    ])(
        'with the flag %s, shows the raffle flow stage with its doors, the share and call to action buttons, or the not found page',
        async (_, isFlagOn, expected) => {
            await renderScene(isFlagOn)

            expect([
                !!stage(),
                document.querySelector('button[data-attr="advent-door-3"]')?.getAttribute('aria-label') ===
                    'Door 3, ready',
                !!screen.queryByText('Raffle draw'),
                share(),
                !!document.querySelector('[data-attr="advent-cta"]'),
                !!document.querySelector('[data-attr="not-found-page"]'),
            ]).toEqual(expected)
        }
    )

    it('holds the share button while a door opens and gives it back once the opening has played', async () => {
        await renderScene(true)

        act(() => fireEvent.click(document.querySelector('[data-attr="advent-door-3"]') as HTMLElement))
        const whileOpening = share()
        await act(async () => {
            await jest.advanceTimersByTimeAsync(ADVENT_FLOW_OPENING_MS + 100)
        })

        expect([whileOpening, share()]).toEqual(['true', 'false'])
    })
})
