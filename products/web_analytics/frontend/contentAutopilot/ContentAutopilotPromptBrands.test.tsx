import { cleanup, render } from '@testing-library/react'

import { ContentAutopilotPromptBrands } from './ContentAutopilotPromptBrands'
import { EXAMPLE_PROMPTS } from './contentAutopilotStoryFixtures'

describe('ContentAutopilotPromptBrands', () => {
    afterEach(() => {
        cleanup()
    })

    it.each([
        ['every brand when they fit', 2, 2, ''],
        ['the five most named and a count of the rest', 7, 5, '+2'],
    ])('shows %s, each brand once', (_, brandCount, logos, more) => {
        const brands = EXAMPLE_PROMPTS[0].brand_coverage!.brands.slice(0, brandCount)
        const { container } = render(<ContentAutopilotPromptBrands brands={brands} />)

        const trigger = container.querySelector('[data-attr="content-autopilot-prompt-brands"]')!
        const shown = Array.from(trigger.querySelectorAll('img')).map((img) => img.getAttribute('src'))
        expect(shown).toHaveLength(logos)
        expect(new Set(shown).size).toBe(logos)
        expect(trigger.textContent).toBe(more)
    })
})
