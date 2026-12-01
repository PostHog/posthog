import { isEvaluableCondition } from './hogflow-utils'

describe('isEvaluableCondition', () => {
    it('treats a filter that targets nothing as absent (compiles to always-true)', () => {
        expect(isEvaluableCondition(undefined)).toBe(false)
        expect(isEvaluableCondition({})).toBe(false)
        expect(isEvaluableCondition({ filters: {} })).toBe(false)
        expect(isEvaluableCondition({ filters: { properties: [] } })).toBe(false)
        expect(isEvaluableCondition({ filters: { properties: [], events: [], actions: [] } })).toBe(false)
        expect(isEvaluableCondition({ filters: { properties: [], bytecode: ['_H', 1, 29] } } as any)).toBe(false)
    })

    it('evaluates a real condition regardless of which filter field expresses it', () => {
        expect(isEvaluableCondition({ filters: { properties: [{ key: 'plan' }] } } as any)).toBe(true)
        expect(isEvaluableCondition({ filters: { events: [{ id: '$pageview' }] } } as any)).toBe(true)
        expect(isEvaluableCondition({ filters: { actions: [{ id: 3 }] } } as any)).toBe(true)
        expect(isEvaluableCondition({ filters: { filter_test_accounts: true } })).toBe(true)
    })
})
