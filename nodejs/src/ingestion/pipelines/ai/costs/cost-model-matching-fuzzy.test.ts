import { CostModelSource, findCostFromModel } from './cost-model-matching'

jest.mock('./providers', () => {
    const gatewayCostsByModel = {
        'sao10k/l3-lunaris-8b': {
            model: 'sao10k/l3-lunaris-8b',
            cost: {
                default: { prompt_token: 0.00000004, completion_token: 0.00000005 },
            },
        },
        'openai/o1-mini': {
            model: 'openai/o1-mini',
            cost: {
                default: { prompt_token: 0.000003, completion_token: 0.000012 },
            },
        },
        'openai/o1-preview': {
            model: 'openai/o1-preview',
            cost: {
                default: { prompt_token: 0.000015, completion_token: 0.00006 },
            },
        },
        'openai/o4-mini:batch': {
            model: 'openai/o4-mini:batch',
            cost: {
                default: { prompt_token: 0.00000055, completion_token: 0.0000022 },
            },
        },
    }

    return {
        gatewayCostsByModel,
        manualCostsByModel: {},
    }
})

describe('findCostFromModel() fuzzy matching', () => {
    it('does not match a short model name inside an unrelated word', () => {
        // `o1` appears inside `sao10k`. Only rows that start the name at a word boundary may match.
        const result = findCostFromModel('o1', {})

        expect(result?.cost.model).not.toBe('sao10k/l3-lunaris-8b')
    })

    it('does not price a name that only appears inside another word', () => {
        const result = findCostFromModel('10k', {})

        expect(result).toBeUndefined()
    })

    it('matches a dated o1 snapshot to its base model', () => {
        const result = findCostFromModel('o1-mini-2024-09-12', {})

        expect(result).toBeDefined()
        expect(result!.cost.model).toBe('openai/o1-mini')
        expect(result!.source).toBe(CostModelSource.Gateway)
    })

    it('resolves a shortened name to the row it is a prefix of', () => {
        const result = findCostFromModel('o1-mi', {})

        expect(result).toBeDefined()
        expect(result!.cost.model).toBe('openai/o1-mini')
    })

    it('does not price an input from a price-variant row it does not name', () => {
        // `:batch` is a half-price variant, so standard traffic must not be priced from it.
        const result = findCostFromModel('o4-mini', {})

        expect(result).toBeUndefined()
    })

    it('prices from a price-variant row when the input names that variant', () => {
        const result = findCostFromModel('o4-mini:batch', {})

        expect(result).toBeDefined()
        expect(result!.cost.model).toBe('openai/o4-mini:batch')
    })
})
