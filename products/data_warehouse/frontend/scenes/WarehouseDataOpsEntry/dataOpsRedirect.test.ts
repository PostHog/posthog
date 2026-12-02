import { dataOpsRedirectTarget, shouldRedirectDataOps } from './dataOpsRedirect'

describe('dataOpsRedirectTarget', () => {
    it.each([
        [{ tab: 'monitoring' }, '/warehouse/queries?tab=performance'],
        [{ tab: 'settings' }, '/warehouse/settings'],
        [{ tab: 'overview' }, '/warehouse/posthog-data'],
        [{}, '/warehouse/posthog-data'],
    ])('sends %j to %s', (searchParams, expected) => {
        expect(dataOpsRedirectTarget(searchParams)).toBe(expected)
    })
})

describe('shouldRedirectDataOps', () => {
    it.each([
        [true, 'trino', true],
        [true, 'duckdb', false],
        [true, null, false],
        [false, 'trino', false],
    ] as const)('console %s, variant %s redirects: %s', (consoleOn, variant, expected) => {
        expect(shouldRedirectDataOps(consoleOn, variant)).toBe(expected)
    })
})
