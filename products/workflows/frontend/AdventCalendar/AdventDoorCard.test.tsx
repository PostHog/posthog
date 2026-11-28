import { render } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { adventCalendarLogic } from './adventCalendarLogic'
import { AdventDoorCard } from './AdventDoorCard'

describe('AdventDoorCard', () => {
    beforeEach(async () => {
        jest.useFakeTimers({ now: new Date(2026, 11, 3, 9, 0), advanceTimers: true })
        window.localStorage.clear()
        initKeaTests()
        await expectLogic(userLogic).toFinishAllListeners()
    })

    afterEach(() => {
        adventCalendarLogic.findMounted()?.unmount()
        jest.useRealTimers()
    })

    it('lays out a locked door card the same in the top and bottom rows, with the weekday and date on single lines, and keeps the date and a translatable ticket count on the present', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/workflow_advent_calendar/results/': { questions: [], ticket_days: [] },
            },
        })
        const logic = adventCalendarLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        const noop = (): void => {}
        const cardOf = (day: number): HTMLElement => {
            const door = logic.values.graph.doors.find((candidate) => candidate.day === day)!
            const { container } = render(
                <AdventDoorCard
                    door={door}
                    face={{ left: 500, top: door.row === 2 ? 600 : 100, size: 56, zoom: 1 }}
                    stage={{ width: 1200, height: 720 }}
                    isOpen
                    isPinned={false}
                    onPin={noop}
                    onAnswer={noop}
                    onTipClick={noop}
                    onClose={noop}
                    onMouseEnter={noop}
                    onMouseLeave={noop}
                />
            )
            return container.querySelector<HTMLElement>('[data-attr="advent-door-card"]')!
        }
        const layout = (card: HTMLElement): string[] => [
            card.className,
            ...Array.from(card.querySelectorAll('*')).map((node) => node.getAttribute('class') ?? node.tagName),
        ]
        const top = cardOf(4)
        const bottom = cardOf(21)

        expect(logic.values.graph.doors.find((door) => door.day === 21)?.row).toBe(2)
        expect(layout(bottom)).toEqual(layout(top))
        expect(bottom.textContent).toBe('21MondayCoffee or teaOpens December 21.')
        expect(top.textContent).toBe('4FridayLockedOpens December 4.')
        const present = cardOf(24)
        expect(present.textContent).toMatch(/Opens December 24\.Open each door on its day to enter the raffle\./)
        expect(Array.from(present.querySelectorAll('span')).map((label) => label.textContent)).toContain(
            'You have 0 tickets.'
        )
    })
})
