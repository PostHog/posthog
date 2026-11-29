import { act, fireEvent, render, RenderResult, screen, within } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { Mocks } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { UserType } from '~/types'

import { adventCalendarLogic } from './adventCalendarLogic'
import { ADVENT_QUESTION_DAYS, ADVENT_QUESTIONS } from './adventContent'
import { AdventRaffleFlowStage } from './AdventRaffleFlowStage'
import { ADVENT_FLOW_OPENING_MS } from './flow/AdventFlowStage'

const UUID = '0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01'
const DAYS = Array.from({ length: 24 }, (_, index) => index + 1)
const DESKTOP = { width: 1200, height: 830 }
const PHONE = { width: 375, height: 700 }
const LANDSCAPE = { width: 700, height: 375 }
const ANSWERS = Object.fromEntries(ADVENT_QUESTION_DAYS.map((day) => [day, ADVENT_QUESTIONS[day].options[0].id]))

function calendarMocks(tickets: number[], replied: number[] = []): Mocks {
    return {
        get: {
            '/api/projects/:team_id/workflow_advent_calendar/results/': { questions: [], ticket_days: tickets },
        },
        post: {
            '/api/projects/:team_id/workflow_advent_calendar/open/': async ({ request }) => {
                const { day } = (await request.json()) as { day: number }
                replied.push(day)
                return [
                    200,
                    { day, opened_at: new Date().toISOString(), ticket_days: [...tickets, day], ticket_earned: true },
                ]
            },
        },
    }
}

describe('AdventRaffleFlowStage', () => {
    let capture: jest.SpyInstance
    let measure: jest.SpyInstance
    let stage: RenderResult | null

    async function renderOn(now: Date, opened: number[], size: { width: number; height: number }): Promise<void> {
        jest.useFakeTimers({ now, advanceTimers: true })
        window.localStorage.setItem(
            'workflows-advent-calendar-progress',
            JSON.stringify({ [UUID]: { opened, answers: ANSWERS } })
        )
        initKeaTests()
        await expectLogic(userLogic).toFinishAllListeners()
        userLogic.actions.loadUserSuccess({ ...userLogic.values.user, uuid: UUID } as UserType)
        measure.mockReturnValue(size as DOMRect)
        adventCalendarLogic.mount()
        await expectLogic(adventCalendarLogic).toFinishAllListeners()
        stage = render(<AdventRaffleFlowStage />)
    }

    const door = (day: number): HTMLElement =>
        document.querySelector(`[data-attr="advent-door-${day}"], [data-attr="advent-hog-${day}"]`) as HTMLElement
    const flight = (): HTMLElement | null => document.querySelector('[data-attr="advent-ticket-flight"]')
    const track = (): HTMLElement => document.querySelector('.AdventFlowStage__track') as HTMLElement
    const advance = async (...steps: number[]): Promise<void> => {
        for (const step of steps) {
            await act(async () => {
                await jest.advanceTimersByTimeAsync(step)
            })
        }
    }

    beforeEach(() => {
        window.localStorage.clear()
        jest.spyOn(window, 'matchMedia').mockReturnValue({ matches: false } as MediaQueryList)
        capture = jest.spyOn(posthog, 'capture').mockImplementation()
        measure = jest.spyOn(HTMLElement.prototype, 'getBoundingClientRect')
        stage = null
    })

    afterEach(() => {
        stage?.unmount()
        adventCalendarLogic.findMounted()?.unmount()
        measure.mockRestore()
        capture.mockRestore()
        jest.restoreAllMocks()
        jest.useRealTimers()
    })

    it.each([
        ['into the doors opened on their day', [1, 3, 4]],
        ['nowhere when no ticket is earned', []],
    ])('draws the gold trail %s', async (_, tickets) => {
        useMocks(calendarMocks(tickets))
        await renderOn(new Date(2026, 11, 6, 9, 0), [1, 2, 3, 4, 5], DESKTOP)
        const dayOf = new Map(adventCalendarLogic.values.graph.doors.map((candidate) => [candidate.id, candidate.day]))

        const goldDays = Array.from(document.querySelectorAll('[data-emphasized="true"]')).map((edge) =>
            dayOf.get(edge.getAttribute('data-edge')?.split('>')[1] ?? '')
        )

        expect(new Set(goldDays)).toEqual(new Set(tickets))
        expect(goldDays).toHaveLength(tickets.length)
    })

    it('opens door 24 into the present with the heart hoggy, then its card once the opening has played', async () => {
        useMocks(calendarMocks([]))
        await renderOn(new Date(2026, 11, 24, 9, 0), DAYS.slice(0, 23), DESKTOP)

        act(() => fireEvent.click(door(24)))
        await advance(ADVENT_FLOW_OPENING_MS - 100)
        const beforeTheEnd = screen.queryByRole('dialog')
        await advance(200, 100)
        const card = screen.getByLabelText('Heart')
        const openDoor = screen.getByLabelText('Door 24, open: Heart')

        expect([
            !!within(openDoor).queryByAltText('Heart'),
            beforeTheEnd,
            screen.queryByRole('dialog') === card,
            !!within(card).queryByText('Open each door on its day to enter the raffle.'),
        ]).toEqual([true, null, true, true])
    })

    it.each([
        ['its close button', 40, (card: HTMLElement) => fireEvent.click(within(card).getByLabelText('Close'))],
        ['a scroll that carries the door above the stage', 4000, () => fireEvent.scroll(track())],
    ])(
        'holds the ticket flight while the door card covers the phone column, then flies it out below the stage once %s closes the card',
        async (_, scrollTop, close) => {
            useMocks(calendarMocks([1]))
            await renderOn(new Date(2026, 11, 3, 9, 0), [1, 2], PHONE)
            act(() => {
                track().scrollTop = 40
            })

            act(() => fireEvent.click(door(3)))
            await advance(ADVENT_FLOW_OPENING_MS, 200, 100)
            const card = screen.getByLabelText('Scientist')
            const isFlyingUnderTheCard = !!flight()
            act(() => {
                track().scrollTop = scrollTop
                close(card)
            })
            await advance(300, 300, 100)

            expect([
                isFlyingUnderTheCard,
                !!flight(),
                track().scrollTop,
                parseFloat(flight()?.style.top ?? '') >= PHONE.height,
            ]).toEqual([false, true, scrollTop, true])
        }
    )

    const notice = (): HTMLElement | null => document.querySelector('[data-attr="advent-ticket-notice"]')
    const landAfterAScrollClosesTheCard = async (): Promise<void> => {
        act(() => {
            track().scrollTop = 4000
            fireEvent.scroll(track())
        })
        await advance(300, 300, 100)
        act(() => fireEvent.animationEnd(flight() as HTMLElement))
    }

    it('shows the ticket notice on the phone stage only once the door card closed and the held flight landed', async () => {
        const replied: number[] = []
        useMocks(calendarMocks([1], replied))
        await renderOn(new Date(2026, 11, 3, 9, 0), [1, 2], PHONE)

        act(() => fireEvent.click(door(3)))
        await advance(ADVENT_FLOW_OPENING_MS, 200, 100)
        const withCardOpen = [[...replied], !!screen.queryByLabelText('Scientist'), !!notice()]
        act(() => {
            track().scrollTop = 4000
            fireEvent.scroll(track())
        })
        await advance(300, 300, 100)
        const inFlight = !!notice()
        act(() => fireEvent.animationEnd(flight() as HTMLElement))
        const top = parseFloat(notice()?.style.top ?? '')

        expect({
            withCardOpen,
            inFlight,
            notice: notice()?.textContent,
            isOnStage: top > 0 && top <= PHONE.height,
            announced: document.querySelector('[data-attr="advent-ticket-live"]')?.textContent,
        }).toEqual({
            withCardOpen: [[3], true, false],
            inFlight: false,
            notice: '1 ticket added to the raffle',
            isOnStage: true,
            announced: '1 ticket added to the raffle',
        })
    })

    it.each([
        ['widens to desktop, at the present', DESKTOP, (left: number) => left > DESKTOP.width / 2],
        ['rotates to landscape, at the stage bottom', LANDSCAPE, (left: number) => left === LANDSCAPE.width / 2],
    ])('keeps the ticket notice on the stage when a scrolled phone stage %s', async (_, size, isPlaced) => {
        const observers = (window.ResizeObserver as unknown as jest.Mock).mock.calls.length
        useMocks(calendarMocks([1]))
        await renderOn(new Date(2026, 11, 3, 9, 0), [1, 2], PHONE)
        act(() => fireEvent.click(door(3)))
        await advance(ADVENT_FLOW_OPENING_MS, 200, 100)
        await landAfterAScrollClosesTheCard()
        const column = track()
        Object.defineProperty(column, 'scrollTop', {
            configurable: true,
            get: () => (column.classList.contains('AdventFlowStage__track--column') ? 4000 : 0),
            set: () => {},
        })

        measure.mockReturnValue(size as DOMRect)
        act(() => {
            for (const [resized] of (window.ResizeObserver as unknown as jest.Mock).mock.calls.slice(observers)) {
                resized([], {})
            }
        })
        const top = parseFloat(notice()?.style.top ?? '')
        const left = parseFloat(notice()?.style.left ?? '')

        expect({
            notice: notice()?.textContent,
            isOnStage: top > 0 && top <= size.height,
            isPlaced: isPlaced(left),
        }).toEqual({ notice: '1 ticket added to the raffle', isOnStage: true, isPlaced: true })
    })
})
