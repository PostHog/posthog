import { render, screen } from '@testing-library/react'

import { ADVENT_QUESTIONS } from './adventContent'
import { drawAdventRewards } from './adventDraw'
import { buildAdventGraph } from './adventGraph'
import { AdventPictureCast } from './AdventPictureCast'

const GRAPH = buildAdventGraph(
    { opened: [1, 2, 3], answers: { 2: 'tim' } },
    4,
    drawAdventRewards('0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01')
)

describe('AdventPictureCast', () => {
    it('shows the hog of each opened door with the answer picked there, as pictures only', () => {
        const { container } = render(<AdventPictureCast graph={GRAPH} />)

        const shown = [1, 2, 3].map((day) => {
            const hog = container.querySelector(`[data-attr="advent-hog-${day}"]`)
            return {
                hog: hog?.querySelector('img')?.getAttribute('alt'),
                pick: hog?.parentElement?.querySelector('[data-attr="advent-door-pick"]')?.textContent ?? null,
            }
        })
        const rewardOf = (day: number): string | undefined =>
            GRAPH.doors.find((door) => door.day === day && door.status === 'open')?.reward?.name

        expect(screen.getAllByRole('img')).toHaveLength(3)
        expect(shown).toEqual([
            { hog: rewardOf(1), pick: null },
            { hog: rewardOf(2), pick: `${ADVENT_QUESTIONS[2].topic}Tim` },
            { hog: rewardOf(3), pick: null },
        ])
        expect(
            container.querySelectorAll(
                'button, a[href], input, select, textarea, [tabindex], [role], [contenteditable]'
            )
        ).toHaveLength(0)
    })
})
