import { act, fireEvent, render, RenderResult, screen, within } from '@testing-library/react'
import { router } from 'kea-router'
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
const CONFLICT = {
    type: 'server_error',
    code: 'conflict',
    detail: 'The door was opened as another person than the signed-in one.',
    attr: null,
}
const ANSWERS = Object.fromEntries(ADVENT_QUESTION_DAYS.map((day) => [day, ADVENT_QUESTIONS[day].options[0].id]))

const ERRORS: Record<number, typeof CONFLICT> = {
    409: CONFLICT,
    500: { ...CONFLICT, code: 'error', detail: 'A server error occurred.' },
}

function calendarMocks(
    tickets: number[],
    earned: boolean | null = true,
    answer: Promise<number> = Promise.resolve(200)
): Mocks {
    return {
        get: {
            '/api/projects/:team_id/workflow_advent_calendar/results/': () => [
                200,
                { questions: [], ticket_days: tickets },
            ],
        },
        post: {
            '/api/projects/:team_id/workflow_advent_calendar/open/': async ({ request }) => {
                const { day } = (await request.json()) as { day: number }
                const status = await answer
                if (status !== 200) {
                    return [status, ERRORS[status]]
                }
                const ticketDays = earned !== false && !tickets.includes(day) ? [...tickets, day] : tickets
                const field = earned === null ? {} : { ticket_earned: earned }
                return [200, { day, opened_at: new Date().toISOString(), ticket_days: ticketDays, ...field }]
            },
        },
    }
}

describe('AdventRaffleFlowStage', () => {
    let capture: jest.SpyInstance
    let measure: jest.SpyInstance
    let stage: RenderResult | null

    async function renderOn(
        now: Date,
        opened: number[],
        size: { width: number; height: number },
        search: Record<string, string> = {}
    ): Promise<void> {
        jest.useFakeTimers({ now, advanceTimers: true })
        window.localStorage.setItem(
            'workflows-advent-calendar-progress',
            JSON.stringify({ [UUID]: { opened, answers: ANSWERS } })
        )
        initKeaTests()
        await expectLogic(userLogic).toFinishAllListeners()
        userLogic.actions.loadUserSuccess({ ...userLogic.values.user, uuid: UUID, is_staff: !!search.day } as UserType)
        router.actions.push('/workflows/advent', search)
        measure.mockReturnValue(size as DOMRect)
        adventCalendarLogic.mount()
        await expectLogic(adventCalendarLogic).toFinishAllListeners()
        stage = render(<AdventRaffleFlowStage />)
    }

    const door = (day: number): HTMLElement =>
        document.querySelector(`[data-attr="advent-door-${day}"], [data-attr="advent-hog-${day}"]`) as HTMLElement
    const flight = (): HTMLElement | null => document.querySelector('[data-attr="advent-ticket-flight"]')
    const track = (): HTMLElement => document.querySelector('.AdventFlowStage__track') as HTMLElement
    const textOf = (dataAttr: string): string | null =>
        document.querySelector(`[data-attr="${dataAttr}"]`)?.textContent ?? null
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

    const openDoorThree = async (size: { width: number; height: number }): Promise<void> => {
        act(() => fireEvent.click(door(3)))
        await advance(ADVENT_FLOW_OPENING_MS, 200, 100)
        const card = document.querySelector('[data-attr="advent-door-card"]')
        if (card && size === PHONE) {
            act(() => fireEvent.click(within(card as HTMLElement).getByLabelText('Close')))
        }
        await advance(300, 300, 100)
    }
    const landFlight = (): void => {
        const flying = flight()
        if (flying) {
            act(() => fireEvent.animationEnd(flying))
        }
    }
    const NOTICE = '1 ticket added to the raffle'

    it.each([
        ['on a phone, at the opened door without scrolling', PHONE, 3, {}, [1], true, [null, NOTICE, '2 tickets']],
        ['on a desktop, at the present once it has landed', DESKTOP, 3, {}, [1], true, [null, NOTICE, '2 tickets']],
        ['nowhere for a door opened late', PHONE, 4, {}, [1], false, [null, null, '1 ticket']],
        ['nowhere for a door the account opened before', PHONE, 3, {}, [1, 3], false, [null, null, '2 tickets']],
        [
            'nowhere when the server does not say a ticket was earned',
            DESKTOP,
            3,
            {},
            [1],
            null,
            [null, null, '2 tickets'],
        ],
        ['nowhere in a preview of the day', DESKTOP, 3, { day: '3' }, [1], true, [null, null, '1 ticket']],
    ])('shows the ticket notice %s', async (_, size, today, search, tickets, earned, expected) => {
        useMocks(calendarMocks(tickets, earned))
        await renderOn(new Date(2026, 11, today, 9, 0), [1, 2], size, search)
        act(() => {
            track().scrollTop = 40
        })
        const top = track().scrollTop

        await openDoorThree(size)
        const noticeBeforeLanding = textOf('advent-ticket-notice')
        landFlight()
        const notice = textOf('advent-ticket-notice')
        const badge = document.querySelector('[data-attr="advent-ticket-notice"]')
        if (badge) {
            act(() => fireEvent.animationEnd(badge))
        }

        expect([noticeBeforeLanding, notice, textOf('advent-ticket-count')]).toEqual(expected)
        expect([track().scrollTop, textOf('advent-ticket-notice'), textOf('advent-ticket-live')]).toEqual([
            top,
            null,
            notice ?? '',
        ])
    })

    it.each([
        ['once the server confirms it', 200, null, [NOTICE, NOTICE, '']],
        ['never when the server refuses it', 409, null, [null, '', '']],
        ['never when the open fails', 500, null, [null, '', '']],
        ['never once a preview of the day opens', 200, '3', [null, '', '']],
    ])('announces a ticket that lands before the server answers %s', async (_, status, previewDay, expected) => {
        let answer: (status: number) => void = () => undefined
        useMocks(calendarMocks([1], true, new Promise((resolve) => (answer = resolve))))
        await renderOn(new Date(2026, 11, 3, 9, 0), [1, 2], DESKTOP)

        await openDoorThree(DESKTOP)
        landFlight()
        const beforeAnswer = [textOf('advent-ticket-notice'), textOf('advent-ticket-live')]
        if (previewDay) {
            act(() => {
                userLogic.actions.loadUserSuccess({ ...userLogic.values.user, is_staff: true } as UserType)
                router.actions.push('/workflows/advent', { day: previewDay })
            })
        }
        answer(status)
        await advance(100)
        const afterAnswer = [textOf('advent-ticket-notice'), textOf('advent-ticket-live')]
        await advance(5000)

        expect(beforeAnswer).toEqual([null, ''])
        expect([...afterAnswer, textOf('advent-ticket-live')]).toEqual(expected)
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
})
