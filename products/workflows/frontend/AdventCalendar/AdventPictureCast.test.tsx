import { render, screen } from '@testing-library/react'

import { drawAdventRewards } from './adventDraw'
import { buildAdventGraph } from './adventGraph'
import { AdventPictureCast } from './AdventPictureCast'

const GRAPH = buildAdventGraph(
    { opened: [1, 2, 3], answers: { 2: 'tim' } },
    4,
    drawAdventRewards('0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01')
)

describe('AdventPictureCast', () => {
    it('shows the hog of each opened door and the answer picked there, as pictures only', () => {
        const { container } = render(<AdventPictureCast graph={GRAPH} />)

        const opened = GRAPH.doors.filter((door) => door.status === 'open')
        expect(opened.map((door) => door.day)).toEqual([1, 2, 3])
        expect(screen.getAllByRole('img').map((image) => image.getAttribute('alt'))).toEqual(
            opened.map((door) => door.reward?.name)
        )
        expect(
            Array.from(container.querySelectorAll('[data-attr="advent-door-pick"]'), (pick) =>
                Array.from(pick.children, (line) => line.textContent)
            )
        ).toEqual([['Favorite founder', 'Tim']])
        expect(container.querySelectorAll('button, a, input, [tabindex]')).toHaveLength(0)
    })
})
