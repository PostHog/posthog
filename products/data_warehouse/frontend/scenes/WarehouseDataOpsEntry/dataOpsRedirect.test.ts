import { dataOpsRedirectTarget } from './dataOpsRedirect'

describe('dataOpsRedirectTarget', () => {
    it.each([
        [true, 'trino', { tab: 'monitoring' }, '/warehouse/queries?tab=performance'],
        [true, 'trino', { tab: 'settings' }, '/warehouse/settings'],
        [true, 'trino', { tab: 'overview' }, '/warehouse/posthog-data'],
        [true, 'trino', {}, '/warehouse/posthog-data'],
        [true, 'duckdb', {}, null],
        [false, 'trino', { tab: 'settings' }, null],
        [false, 'duckdb', {}, null],
        [true, null, {}, '/data-management/sources'],
        [false, null, {}, '/data-management/sources'],
        [false, null, { tab: 'monitoring' }, '/data-management/sources'],
    ] as const)('console %s, variant %s, params %j redirects to %s', (consoleOn, variant, searchParams, expected) => {
        expect(dataOpsRedirectTarget(consoleOn, variant, searchParams)).toBe(expected)
    })
})
