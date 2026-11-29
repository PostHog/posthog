import { render } from '@testing-library/react'

import { ADVENT_QUESTIONS } from './adventContent'
import { drawAdventRewards } from './adventDraw'
import { buildAdventGraph, openDoors } from './adventGraph'
import { AdventShareCard } from './AdventShareCard'

const REWARDS = drawAdventRewards('0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01')
const DAYS = Array.from({ length: 24 }, (_, index) => index + 1)

const doorsShown = (container: HTMLElement): string[] =>
    Array.from(container.querySelectorAll('[data-attr^="advent-hog-"], [data-attr^="advent-door-"]'))
        .map((door) => door.getAttribute('data-attr') ?? '')
        .filter((attr) => attr !== 'advent-door-pick')

const answerRows = (container: HTMLElement): string[][] =>
    Array.from(container.querySelectorAll('[data-attr="advent-door-pick"]')).map((row) =>
        Array.from(row.children).map((child) => child.textContent ?? '')
    )

describe('AdventShareCard', () => {
    it('shows one door a day in calendar order, with the hog of each opened door, and nothing a viewer could click', () => {
        const graph = buildAdventGraph({ opened: [1, 2, 3, 5], answers: { 2: 'tim', 5: 'no' } }, 6, REWARDS)
        const { container } = render(<AdventShareCard graph={graph} openCount={4} />)

        expect(doorsShown(container)).toEqual(
            DAYS.map((day) => ([1, 2, 3, 5].includes(day) ? `advent-hog-${day}` : `advent-door-${day}`))
        )
        expect(
            Array.from(container.querySelectorAll('[data-attr^="advent-hog-"] img')).map((img) =>
                img.getAttribute('alt')
            )
        ).toEqual(openDoors(graph).map((door) => door.reward?.name))
        expect(container.textContent).toContain('4 of 24 doors open')
        expect(
            container.querySelectorAll(
                'button, a[href], input, select, textarea, [tabindex], [role], [contenteditable]'
            )
        ).toHaveLength(0)
    })

    it.each<[string, number[], Record<number, string>, string[][]]>([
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

        expect(answerRows(container)).toEqual(expected)
        expect(container.querySelector('.AdventShare__answers') !== null).toBe(expected.length > 0)
        expect(container.textContent).not.toContain('%')
    })
})
