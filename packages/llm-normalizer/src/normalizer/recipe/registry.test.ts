import { cases } from 'products/ai_observability/shared/normalizer_cases.json'

import { RecipeNormalizer } from './recipeNormalizer'
import { loadRecipes } from './registry'

describe('recipe registry', () => {
    it('loads the bundled recipes', () => {
        const recipes = loadRecipes()
        expect(recipes.length).toBeGreaterThan(0)
        expect(recipes.every((r) => typeof r.id === 'string' && r.id.length > 0)).toBe(true)
    })

    it('has unique recipe ids', () => {
        const ids = loadRecipes().map((recipe) => recipe.id)
        expect(new Set(ids).size).toBe(ids.length)
    })

    it.each(['Anthropic keeps embedded calls with an empty wrapper', 'Anthropic uses populated wrapper calls once'])(
        '%s',
        (name) => {
            const fixture = cases.find((item) => item.name === name)
            if (!fixture) {
                throw new Error(`Missing shared normalizer case: ${name}`)
            }

            expect(fixture.call).toBe('normalizeMessage')
            const { messages, recognized } = new RecipeNormalizer().normalizeMessage(
                fixture.input,
                fixture.default_role
            )

            expect(recognized).toBe(fixture.expected.recognized)
            expect(messages).toEqual(fixture.expected.messages)
        }
    )
})
