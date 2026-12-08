import { Experiment } from '~/types'

import {
    buildExperimentScope,
    experimentScannerName,
    experimentScannerParams,
    parseExperimentScannerParams,
    prefillScannerForExperiment,
    reconcileVariantKey,
    scannerBalancesVariants,
    scannerExperimentScope,
    scopeDraftOf,
    redactedScopeSummary,
    watchesAnExperiment,
} from './experimentTargeting'
import type { ReplayScanner } from './types'

const experiment = {
    id: 7,
    name: 'Checkout redesign',
    feature_flag_key: 'checkout-redesign',
    feature_flag: {
        filters: {
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
            },
        },
    },
    exposure_criteria: { filterTestAccounts: true },
} as unknown as Experiment

describe('buildExperimentScope', () => {
    it('names every variant when the picker is empty, because a scope has no wildcard', () => {
        expect(buildExperimentScope({ experimentId: 7, variants: null }, experiment)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['control', 'test'],
            variants_source: 'all_at_creation',
        })
    })

    it('marks a picked subset as user, so the launch receiver leaves it alone', () => {
        expect(buildExperimentScope({ experimentId: 7, variants: ['test'] }, experiment)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['test'],
            variants_source: 'user',
        })
    })

    it('marks a picked full set as all_at_creation, so a later variant is added to it', () => {
        expect(buildExperimentScope({ experimentId: 7, variants: ['control', 'test'] }, experiment)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['control', 'test'],
            variants_source: 'all_at_creation',
        })
    })

    it('carries balance and start_on_launch only when they differ from the defaults', () => {
        expect(
            buildExperimentScope(
                { experimentId: 7, variants: ['test'], balance: false, startOnLaunch: true },
                experiment
            )
        ).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['test'],
            variants_source: 'user',
            balance: false,
            start_on_launch: true,
        })
        expect(
            buildExperimentScope(
                { experimentId: 7, variants: ['test'], balance: true, startOnLaunch: false },
                experiment
            )
        ).toEqual({ kind: 'experiment', experiment_id: 7, variants: ['test'], variants_source: 'user' })
    })

    it('answers null without an experiment, because the column would refuse it', () => {
        expect(buildExperimentScope({ experimentId: null, variants: null }, experiment)).toBeNull()
    })

    it('leaves variants off when the experiment has not loaded, rather than claiming an empty set', () => {
        // The form blocks this save, so the shape never reaches the API. Dropping the experiment
        // here instead would create a scanner that sweeps every session its filters match.
        expect(buildExperimentScope({ experimentId: 7, variants: null }, null)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
        })
    })

    it('keeps an explicit pick when the experiment has not loaded', () => {
        // A pick that cannot be compared against the full set reads as a subset.
        expect(buildExperimentScope({ experimentId: 7, variants: ['control'] }, null)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['control'],
            variants_source: 'user',
        })
    })

    it('keeps the stored source when an edit lands before the experiment loads', () => {
        // Saved as `user`, the launch receiver stops extending it when a variant is added.
        const stored = {
            kind: 'experiment' as const,
            experiment_id: 7,
            variants: ['control', 'test'],
            variants_source: 'all_at_creation' as const,
        }
        expect(buildExperimentScope({ experimentId: 7, variants: ['control', 'test'] }, null, stored)).toEqual(stored)
    })

    it('recomputes the source once the variants actually change', () => {
        const stored = {
            kind: 'experiment' as const,
            experiment_id: 7,
            variants: ['control', 'test'],
            variants_source: 'all_at_creation' as const,
        }
        expect(buildExperimentScope({ experimentId: 7, variants: ['control'] }, experiment, stored)).toEqual({
            kind: 'experiment',
            experiment_id: 7,
            variants: ['control'],
            variants_source: 'user',
        })
    })
})

describe('scopeDraftOf', () => {
    it('starts an edit from the stored scope, so a resend does not narrow it', () => {
        const scanner = {
            scanner_type: 'summarizer',
            scope: {
                kind: 'experiment',
                experiment_id: 7,
                variants: ['test'],
                variants_source: 'user',
                balance: false,
            },
        } as unknown as ReplayScanner
        expect(scopeDraftOf(scanner)).toEqual({
            experimentId: 7,
            variants: ['test'],
            balance: false,
            startOnLaunch: undefined,
        })
    })

    it('answers null for a scanner that watches nothing', () => {
        expect(scopeDraftOf({ scanner_type: 'summarizer' } as unknown as ReplayScanner)).toBeNull()
        expect(scopeDraftOf(null)).toBeNull()
    })

    it('round-trips a stored scope through the builder unchanged', () => {
        const stored = {
            kind: 'experiment',
            experiment_id: 7,
            variants: ['control', 'test'],
            variants_source: 'all_at_creation',
        }
        const scanner = { scanner_type: 'summarizer', scope: stored } as unknown as ReplayScanner
        const draft = scopeDraftOf(scanner)
        expect(draft).not.toBeNull()
        expect(buildExperimentScope(draft!, experiment)).toEqual(stored)
    })
})

describe('experimentTargeting', () => {
    it.each([[{ experimentId: 7, variantKey: null }], [{ experimentId: 7, variantKey: 'test' }]])(
        'deep-link params round-trip through the parser: %j',
        (params) => {
            expect(parseExperimentScannerParams(experimentScannerParams(params))).toEqual(params)
        }
    )

    it.each([
        [{}],
        [{ experiment: 'not-a-number' }],
        [{ experiment: '-3' }],
        [{ variant: 'test' }],
        // kea-router coerces `?experiment=true` to boolean true, and Number(true) is 1; without a
        // type guard that would prefill experiment 1 rather than parse as null.
        [{ experiment: true }],
        [{ experiment: false }],
    ])('params without a valid experiment id parse as null: %j', (searchParams) => {
        expect(parseExperimentScannerParams(searchParams)).toBeNull()
    })

    it.each([
        // kea-router hands single numeric query values back as numbers, not strings. The router
        // values, not the stringified ones experimentScannerParams emits, are what the parser sees.
        [{ experiment: 7 }, { experimentId: 7, variantKey: null }],
        [
            { experiment: 7, variant: 1 },
            { experimentId: 7, variantKey: '1' },
        ],
    ])('parses raw router values (numbers, not strings): %j', (searchParams, expected) => {
        expect(parseExperimentScannerParams(searchParams)).toEqual(expected)
    })

    it.each([
        // No selection means all variants, so null stays null.
        [null, null],
        // A valid variant survives.
        ['test', 'test'],
        // A stale key the experiment no longer has drops to all variants rather than an impossible target.
        ['old-variant', null],
    ])('reconciles the requested variant key against the experiment: %j', (requested, expected) => {
        expect(reconcileVariantKey(experiment, requested)).toEqual(expected)
    })

    it.each([
        ['test', ['test']],
        [null, null],
    ])('prefills an experiment scanner for variant %j, with no exposure in the query', (variantKey, variants) => {
        // A monitor template, because the prefill must replace the type: the API refuses legacy
        // targeting, so only the experiment type can watch an experiment.
        const scanner = {
            name: 'Frustration score',
            scanner_type: 'monitor',
            scanner_config: { prompt: 'Did they get stuck?' },
            query: { kind: 'RecordingsQuery' },
        } as unknown as ReplayScanner

        const prefilled = prefillScannerForExperiment(scanner, { experiment, variantKey }, 'experimentType')

        expect(prefilled).toMatchObject({
            scanner_type: 'experiment',
            scanner_config: { experiment_id: 7, variants, balance_variants: true },
            experiment_targeting: null,
        })
        expect(prefilled.query?.filter_test_accounts).toBe(true)
        // Exposure must never enter the query blob: the API rejects it there.
        expect(prefilled.query).not.toHaveProperty('experiment_exposure')

        // Until the flag is on for a team, the template keeps its type and gets legacy targeting.
        expect(prefillScannerForExperiment(scanner, { experiment, variantKey }, 'legacyTargeting')).toMatchObject({
            scanner_type: 'monitor',
            experiment_targeting: { experiment_id: 7, variant: variantKey },
        })

        // Under the scope flag the answer format is kept and the experiment moves to the column:
        // the experiment type is retired there, so naming it would build a payload the API refuses.
        const scoped = prefillScannerForExperiment(scanner, { experiment, variantKey }, 'scope')
        expect(scoped).toMatchObject({
            scanner_type: 'monitor',
            scope: {
                kind: 'experiment',
                experiment_id: 7,
                variants: variantKey ? [variantKey] : ['control', 'test'],
                variants_source: variantKey ? 'user' : 'all_at_creation',
            },
            experiment_targeting: null,
        })
        expect(scoped.query?.filter_test_accounts).toBe(true)
    })

    it.each([
        ['Frustration score', 'Checkout redesign', 'Frustration score: Checkout redesign'],
        ['', 'Checkout redesign', 'Checkout redesign'],
        ['Base', 'x'.repeat(300), `Base: ${'x'.repeat(249)}`],
    ])('experimentScannerName(%j, …) fits the 255-char model limit', (base, experimentName, expected) => {
        expect(experimentScannerName(base, experimentName)).toEqual(expected)
    })

    // The three stores a scanner can hold its experiment in. A row carries more than one while the
    // save mirror keeps them in step; the order decides what the editor shows mid-edit, when only
    // the older store has what the person just typed.
    it.each([
        [
            'the scope column',
            { scope: { kind: 'experiment', experiment_id: 7, variants: ['control'] } },
            { experimentId: 7, variants: ['control'] },
        ],
        [
            'a scope that names no variant',
            { scope: { kind: 'experiment', experiment_id: 7 } },
            { experimentId: 7, variants: null },
        ],
        [
            'the experiment type config',
            { scanner_type: 'experiment', scanner_config: { prompt: 'p', experiment_id: 7, variants: ['test'] } },
            { experimentId: 7, variants: ['test'] },
        ],
        [
            'the legacy targeting column',
            { experiment_targeting: { experiment_id: 7, variant: 'control' } },
            { experimentId: 7, variants: ['control'] },
        ],
        [
            // With the scope flag off the older store still wins: the form holds an in-progress
            // edit there while the column holds what was saved.
            'a legacy store ahead of the scope column when they disagree',
            {
                scope: { kind: 'experiment', experiment_id: 7, variants: ['control'] },
                experiment_targeting: { experiment_id: 9, variant: 'test' },
            },
            { experimentId: 9, variants: ['test'] },
        ],
    ])('scannerExperimentScope reads %s', (_label, fields, expected) => {
        const scanner = { scanner_type: 'monitor', scanner_config: { prompt: 'p' }, ...fields } as ReplayScanner

        expect(scannerExperimentScope(scanner)).toEqual(expected)
    })

    it('reads the scope ahead of the legacy column when the scope field owns targeting', () => {
        // Mid-edit the picker has written the new variant to the scope while the column still
        // holds what was saved.
        const scanner = {
            scanner_type: 'monitor',
            scanner_config: { prompt: 'p' },
            scope: { kind: 'experiment', experiment_id: 7, variants: ['test'] },
            experiment_targeting: { experiment_id: 7, variant: 'control' },
        } as unknown as ReplayScanner

        expect(scannerExperimentScope(scanner, true)).toEqual({ experimentId: 7, variants: ['test'] })
        expect(scannerExperimentScope(scanner, false)).toEqual({ experimentId: 7, variants: ['control'] })
    })

    it('watchesAnExperiment follows the scope, not the type', () => {
        const scoped = {
            scanner_type: 'summarizer',
            scanner_config: { prompt: 'p' },
            scope: { kind: 'experiment', experiment_id: 7, variants: ['control'] },
        } as ReplayScanner
        const legacyType = {
            scanner_type: 'experiment',
            scanner_config: { prompt: 'p', experiment_id: 7 },
        } as ReplayScanner
        const plain = { scanner_type: 'monitor', scanner_config: { prompt: 'p' } } as ReplayScanner

        expect(watchesAnExperiment(scoped)).toBe(true)
        expect(watchesAnExperiment(legacyType)).toBe(true)
        expect(watchesAnExperiment(plain)).toBe(false)
        expect(watchesAnExperiment(null)).toBe(false)
    })

    it.each([
        ['a scope the API withheld', { scope: null, scope_summary: 'An experiment' }, 'An experiment'],
        [
            'a scope this reader can open',
            { scope: { kind: 'experiment', experiment_id: 7 }, scope_summary: 'An experiment' },
            null,
        ],
        [
            'legacy targeting this reader can open',
            { experiment_targeting: { experiment_id: 7 }, scope_summary: 'An experiment' },
            null,
        ],
        ['a scanner watching no experiment', { scope: null, scope_summary: null }, null],
    ])('redactedScopeSummary reports %s', (_label, saved, expected) => {
        expect(redactedScopeSummary(saved as ReplayScanner)).toBe(expected)
    })

    // Clearing the targeting leaves the saved summary behind until the next save. Reading that as
    // redaction kept the banner claiming an experiment and hid the warning that the scanner now
    // scans every recording.
    it('stops watching an experiment once the edit clears the targeting', () => {
        const saved = {
            scanner_type: 'monitor',
            scanner_config: { prompt: 'p' },
            scope: { kind: 'experiment', experiment_id: 7, variants: ['control'] },
            scope_summary: 'An experiment, 1 variant',
        } as ReplayScanner
        const cleared = { scanner_type: 'monitor', scanner_config: { prompt: 'p' } } as ReplayScanner

        expect(watchesAnExperiment(saved, saved)).toBe(true)
        expect(watchesAnExperiment(cleared, saved)).toBe(false)
    })

    it.each([
        ['no scanner', null],
        ['a scanner watching nothing', {}],
        ['a scope of an unknown kind', { scope: { kind: 'funnel', experiment_id: 7 } }],
    ])('scannerExperimentScope answers null for %s', (_label, fields) => {
        const scanner =
            fields && ({ scanner_type: 'monitor', scanner_config: { prompt: 'p' }, ...fields } as ReplayScanner)

        expect(scannerExperimentScope(scanner as ReplayScanner | null)).toBeNull()
    })
})

describe('scannerExperimentScope', () => {
    it('finds the experiment of a scoped scanner whose config was cleared', () => {
        const migrated = {
            scanner_type: 'experiment',
            scanner_config: {},
            scope: { kind: 'experiment', experiment_id: 7, variants: ['control', 'test'] },
        } as unknown as ReplayScanner

        expect(scannerExperimentScope(migrated, true)).toEqual({ experimentId: 7, variants: ['control', 'test'] })
        expect(watchesAnExperiment(migrated)).toBe(true)
    })
})

describe('scannerBalancesVariants', () => {
    const scoped = (balance?: boolean): ReplayScanner =>
        ({
            scanner_type: 'monitor',
            scope: {
                kind: 'experiment',
                experiment_id: 7,
                variants: ['control', 'test'],
                ...(balance === undefined ? {} : { balance }),
            },
        }) as unknown as ReplayScanner

    it('reports a scoped scanner that does not balance, so the counts are not called sampled', () => {
        // The readout tells the reader whether counts follow sampling or traffic. Read off the type
        // alone, every scoped scanner claimed balancing the backend does not do.
        expect(scannerBalancesVariants(scoped(false))).toBe(false)
    })

    it('treats an unset balance as balancing, the way the backend does', () => {
        expect(scannerBalancesVariants(scoped())).toBe(true)
        expect(scannerBalancesVariants(scoped(true))).toBe(true)
    })

    it('still reads the retired type from its own config', () => {
        const legacy = {
            scanner_type: 'experiment',
            scanner_config: { experiment_id: 7, balance_variants: false },
        } as unknown as ReplayScanner

        expect(scannerBalancesVariants(legacy)).toBe(false)
    })

    it('reports no balancing for a single watched variant, as the sampler does', () => {
        const oneArm = {
            scanner_type: 'monitor',
            scope: { kind: 'experiment', experiment_id: 7, variants: ['test'] },
        } as unknown as ReplayScanner

        expect(scannerBalancesVariants(oneArm)).toBe(false)
    })

    it('reads a scope written against the retired type, whose config no longer holds the setting', () => {
        const migrated = {
            scanner_type: 'experiment',
            scanner_config: {},
            scope: { kind: 'experiment', experiment_id: 7, variants: ['control', 'test'], balance: false },
        } as unknown as ReplayScanner

        expect(scannerBalancesVariants(migrated)).toBe(false)
    })
})
