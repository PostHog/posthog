import { isInaccessible, render, within } from '@testing-library/react'

import { ADVENT_QUESTION_DAYS, ADVENT_QUESTIONS } from './adventContent'
import { drawAdventRewards } from './adventDraw'
import { buildAdventGraph, openDoors } from './adventGraph'
import { AdventPresent } from './AdventPresent'
import { AdventShareCard } from './AdventShareCard'

const REWARDS = drawAdventRewards('0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01')
const DAYS = Array.from({ length: 24 }, (_, index) => index + 1)

const INTERACTIVE =
    'button, a[href], input, select, textarea, [tabindex], [contenteditable], [role="button"], [role="link"], [role="checkbox"], [role="switch"], [role="tab"], [role="menuitem"]'

const doorsSeen = (container: HTMLElement): HTMLElement[] =>
    within(within(container).getAllByRole('list')[0]).getAllByRole('listitem')

const answerRows = (container: HTMLElement): HTMLElement[] => {
    const answerList = within(container).getAllByRole('list')[1]
    return answerList ? within(answerList).getAllByRole('listitem') : []
}

const readableText = (row: HTMLElement): string =>
    [...row.querySelectorAll('span:not([aria-hidden] *, [aria-hidden])')]
        .filter((span) => span.children.length === 0)
        .map((span) => span.textContent)
        .join('')

const markOf = (row: HTMLElement): { mark: string; isHidden: boolean } | null => {
    const mark = row.querySelector<HTMLElement>('.AdventShare__mark')
    if (!mark) {
        return null
    }
    const shown = mark.querySelector('img')
        ? mark.classList.contains('AdventShare__mark--portrait')
            ? 'portrait'
            : 'hog'
        : (mark.textContent ?? '')
    return { mark: shown, isHidden: isInaccessible(mark) }
}

describe('AdventShareCard', () => {
    it('shows every day in calendar order, the number of each closed door and the hog of each opened one, and nothing a viewer could click', () => {
        const opened = [1, 2, 3, 5]
        const graph = buildAdventGraph({ opened, answers: { 2: 'tim', 5: 'no' } }, 6, REWARDS)
        const { container } = render(<AdventShareCard graph={graph} openCount={opened.length} />)

        const hogNames = new Map(openDoors(graph).map((door) => [door.day, door.reward?.name]))
        expect(
            doorsSeen(container).map((door) => door.querySelector('img')?.getAttribute('alt') ?? door.textContent)
        ).toEqual(DAYS.map((day) => (opened.includes(day) ? hogNames.get(day) : String(day))))
        expect(container.textContent).toContain('4 of 24 doors open')
        expect(container.querySelectorAll(INTERACTIVE)).toHaveLength(0)
    })

    it.each<[string, number[], boolean]>([
        ['a wrapped present for a closed day 24', [1, 2, 3], true],
        ['the hog of an opened day 24', DAYS, false],
    ])('shows %s', (_, opened, isPresent) => {
        const answers = Object.fromEntries(
            ADVENT_QUESTION_DAYS.filter((day) => opened.includes(day)).map((day) => [
                day,
                ADVENT_QUESTIONS[day].options[0].id,
            ])
        )
        const graph = buildAdventGraph({ opened, answers }, 25, REWARDS)
        const { container } = render(<AdventShareCard graph={graph} openCount={opened.length} />)
        const presentArt = render(<AdventPresent />).container.querySelector('svg')?.innerHTML

        const lastDoor = doorsSeen(container)[23]
        const hog = openDoors(graph).find((door) => door.day === 24)?.reward?.name
        const dayNumber = within(lastDoor).queryByText('24')
        expect(lastDoor.querySelector('svg')?.innerHTML).toBe(isPresent ? presentArt : undefined)
        expect(dayNumber !== null && !isInaccessible(dayNumber)).toBe(isPresent)
        expect(lastDoor.querySelector('img')?.getAttribute('alt') ?? lastDoor.textContent).toBe(isPresent ? '24' : hog)
    })

    it.each<[string, number[], Record<number, string>, [string, string, string][]]>([
        ['no answers panel before any question is answered', [1], {}, []],
        [
            'each answered question with only the answer picked there, and the mark of that answer',
            Array.from({ length: 18 }, (_, index) => index + 1),
            { 2: 'tim', 5: 'no', 18: 'yes' },
            [
                [ADVENT_QUESTIONS[2].prompt, 'Tim', 'portrait'],
                [ADVENT_QUESTIONS[5].prompt, 'No', '🍕'],
                [ADVENT_QUESTIONS[18].prompt, 'Ship it', 'hog'],
            ],
        ],
    ])('shows %s', (_, opened, answers, expected) => {
        const graph = buildAdventGraph({ opened, answers }, Math.max(...opened) + 1, REWARDS)
        const { container } = render(<AdventShareCard graph={graph} openCount={opened.length} />)

        const rows = answerRows(container)
        expect(rows.map(readableText)).toEqual(expected.map(([prompt, pick]) => prompt + pick))
        expect(rows.map(markOf)).toEqual(expected.map(([, , mark]) => ({ mark, isHidden: true })))
        expect(container.textContent?.includes('Your answers')).toBe(expected.length > 0)
        expect(container.textContent).not.toContain('%')
    })
})
