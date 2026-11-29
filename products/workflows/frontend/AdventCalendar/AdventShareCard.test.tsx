import { render, within } from '@testing-library/react'
import { renderToStaticMarkup } from 'react-dom/server'

import { ADVENT_QUESTIONS } from './adventContent'
import { drawAdventRewards } from './adventDraw'
import { adventDayColor, buildAdventGraph, openDoors } from './adventGraph'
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

    it('gives the closed red and yellow doors a darker number than their border, so the number reads on the white tile', () => {
        const graph = buildAdventGraph({ opened: [], answers: {} }, 1, REWARDS)
        const markup = document.createElement('div')
        markup.innerHTML = renderToStaticMarkup(<AdventShareCard graph={graph} openCount={0} />)

        const darkened = doorsSeen(markup)
            .map((door) => [door.textContent, door.getAttribute('style')?.match(/(?:^|;)\s*color:\s*([^;]+)/)?.[1]])
            .filter(([day, ink]) => ink !== adventDayColor(Number(day)))

        expect(darkened).toEqual(
            DAYS.filter((day) => day % 4 === 0 || day % 4 === 3).map((day) => [
                String(day),
                day % 4 === 0 ? 'var(--color-red-600)' : 'var(--color-yellow-700)',
            ])
        )
    })

    it.each<[string, number[], Record<number, string>, [string, string][]]>([
        ['no answers panel before any question is answered', [1], {}, []],
        [
            'each answered question with only the answer picked there',
            [1, 2, 3, 4, 5],
            { 2: 'tim', 5: 'no' },
            [
                [ADVENT_QUESTIONS[2].prompt, 'Tim'],
                [ADVENT_QUESTIONS[5].prompt, 'No'],
            ],
        ],
    ])('shows %s', (_, opened, answers, expected) => {
        const graph = buildAdventGraph({ opened, answers }, Math.max(...opened) + 1, REWARDS)
        const { container } = render(<AdventShareCard graph={graph} openCount={opened.length} />)

        const rows = answerRows(container)
        expect(rows).toHaveLength(expected.length)
        expected.forEach(([prompt, pick], index) => {
            within(rows[index]).getByText(prompt)
            within(rows[index]).getByText(pick)
        })
        expect(container.textContent?.includes('Your answers')).toBe(expected.length > 0)
        expect(container.textContent).not.toContain('%')
    })
})
