import { RecipeNormalizer } from './recipeNormalizer'
import { loadRecipes } from './registry'

describe('loadRecipes', () => {
    it('loads the bundled recipes', () => {
        const recipes = loadRecipes()
        expect(recipes.length).toBeGreaterThan(0)
        expect(recipes.every((r) => typeof r.id === 'string' && r.id.length > 0)).toBe(true)
    })

    it('has unique recipe ids', () => {
        const ids = loadRecipes().map((recipe) => recipe.id)
        expect(new Set(ids).size).toBe(ids.length)
    })
})

describe('Anthropic trace normalization', () => {
    const message = {
        role: 'assistant',
        content: [
            { type: 'text', text: 'I will check the current inventory.' },
            { type: 'tool_use', id: 'toolu_inventory', name: 'inventory', input: { sku: 'abc' } },
        ],
    }

    it('keeps an in-content tool call when the top-level list is empty', () => {
        const { messages, recognized } = new RecipeNormalizer().normalizeMessage(
            { ...message, tool_calls: [] },
            'assistant'
        )

        expect(recognized).toBe(true)
        expect(messages.flatMap((item) => item.tool_calls ?? [])).toEqual([
            {
                type: 'function',
                id: 'toolu_inventory',
                function: { name: 'inventory', arguments: { sku: 'abc' } },
            },
        ])
    })

    it('uses just the enriched call when both fields contain the same call', () => {
        const { messages } = new RecipeNormalizer().normalizeMessage(
            {
                ...message,
                tool_calls: [{ id: 'toolu_inventory', name: 'inventory', args: { sku: 'abc', site: 'east' } }],
            },
            'assistant'
        )

        expect(messages.flatMap((item) => item.tool_calls ?? [])).toEqual([
            {
                type: 'function',
                id: 'toolu_inventory',
                function: { name: 'inventory', arguments: { sku: 'abc', site: 'east' } },
            },
        ])
    })
})
