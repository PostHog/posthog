import { render } from '@testing-library/react'

import { drawAdventRewards } from './adventDraw'
import { buildAdventGraph } from './adventGraph'
import { AdventPictureCast } from './AdventPictureCast'

const GRAPH = buildAdventGraph(
    { opened: [1, 2, 3], answers: { 2: 'tim' } },
    4,
    drawAdventRewards('0190d8a2-1c4e-7b3a-9f21-5a6b7c8d9e01')
)

describe('AdventPictureCast', () => {
    it('shows the share preview hogs as pictures, not as controls', () => {
        const { container } = render(<AdventPictureCast graph={GRAPH} />)

        expect(container.querySelectorAll('button')).toHaveLength(0)
        expect(container.querySelector('[data-attr="advent-hog-1"] img')).not.toBeNull()
    })
})
