import { entityFilterLogic } from 'scenes/insights/filters/ActionFilter/entityFilterLogic'

import experimentJson from '~/mocks/fixtures/api/experiments/_experiment_launched.json'
import {
    CachedNewExperimentQueryResponse,
    EventsNode,
    ExperimentEventExposureConfig,
    ExperimentExposureConfig,
    ExperimentMetric,
    ExperimentMetricType,
    NodeKind,
    ProductKey,
} from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import {
    AccessControlLevel,
    EventPropertyFilter,
    Experiment,
    FeatureFlagBucketingIdentifier,
    FeatureFlagEvaluationRuntime,
    FeatureFlagRulesV2ExperimentRule,
    FeatureFlagRulesV2Rule,
    FeatureFlagType,
    FeatureFlagWithV1Config,
    PropertyFilterType,
    PropertyOperator,
} from '~/types'

import { getNiceTickValues } from 'products/experiments/frontend/components/MetricsView/shared/utils'

import {
    type ExperimentSavedMetric,
    FUNNEL_DATA_WAREHOUSE_COMPLETION_REASON,
    FUNNEL_SERVER_SIDE_COMPLETION_REASON,
    NOT_A_FUNNEL_REASON,
    experimentRuleError,
    exposureConfigToSeries,
    featureFlagEligibleForExperiment,
    getBaselineVariantKey,
    getDisplayOrderedIndices,
    getEventCountQuery,
    getExperimentVariants,
    getFlagVariants,
    getFunnelDropoffReason,
    getMetricIncompleteReason,
    getSessionLinkabilityEventNames,
    hasFreeExperimentRule,
    isEvenlyDistributed,
    isLegacyExperiment,
    isLegacyExperimentQuery,
    linkedFlagConfig,
    metricResults,
    percentageDistribution,
    seriesToExposureConfig,
    sharedMetricsToExperimentMetrics,
    toConcurrencyPayload,
    toExperimentWritePayload,
    withoutProjectedFlagConfig,
} from './utils'

describe('utils', () => {
    describe('percentageDistribution', () => {
        it('given variant count, calculates correct rollout percentages', async () => {
            expect(percentageDistribution(1)).toEqual([100])
            expect(percentageDistribution(2)).toEqual([50, 50])
            expect(percentageDistribution(3)).toEqual([34, 33, 33])
            expect(percentageDistribution(4)).toEqual([25, 25, 25, 25])
            expect(percentageDistribution(5)).toEqual([20, 20, 20, 20, 20])
            expect(percentageDistribution(6)).toEqual([17, 17, 17, 17, 16, 16])
            expect(percentageDistribution(7)).toEqual([15, 15, 14, 14, 14, 14, 14])
            expect(percentageDistribution(8)).toEqual([13, 13, 13, 13, 12, 12, 12, 12])
            expect(percentageDistribution(9)).toEqual([12, 11, 11, 11, 11, 11, 11, 11, 11])
            expect(percentageDistribution(10)).toEqual([10, 10, 10, 10, 10, 10, 10, 10, 10, 10])
            expect(percentageDistribution(11)).toEqual([10, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9])
            expect(percentageDistribution(12)).toEqual([9, 9, 9, 9, 8, 8, 8, 8, 8, 8, 8, 8])
            expect(percentageDistribution(13)).toEqual([8, 8, 8, 8, 8, 8, 8, 8, 8, 7, 7, 7, 7])
            expect(percentageDistribution(14)).toEqual([8, 8, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7])
            expect(percentageDistribution(15)).toEqual([7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 6, 6, 6, 6, 6])
            expect(percentageDistribution(16)).toEqual([7, 7, 7, 7, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6])
            expect(percentageDistribution(17)).toEqual([6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 5, 5])
            expect(percentageDistribution(18)).toEqual([6, 6, 6, 6, 6, 6, 6, 6, 6, 6, 5, 5, 5, 5, 5, 5, 5, 5])
            expect(percentageDistribution(19)).toEqual([6, 6, 6, 6, 6, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5])
            expect(percentageDistribution(20)).toEqual([5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5])
        })
    })

    describe('isEvenlyDistributed', () => {
        it.each([
            {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
                expected: true,
            },
            {
                variants: [
                    { key: 'control', rollout_percentage: 34 },
                    { key: 'test', rollout_percentage: 33 },
                    { key: 'test-2', rollout_percentage: 33 },
                ],
                expected: true,
            },
            {
                variants: [
                    { key: 'control', rollout_percentage: 20 },
                    { key: 'test', rollout_percentage: 80 },
                ],
                expected: false,
            },
            {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 30 },
                    { key: 'test-2', rollout_percentage: 20 },
                ],
                expected: false,
            },
            { variants: [], expected: true },
        ])('returns $expected for variants with percentages $variants', ({ variants, expected }) => {
            expect(isEvenlyDistributed(variants)).toBe(expected)
        })
    })

    describe('getMetricIncompleteReason for percentile metrics', () => {
        const quantileMetric = (quantile: number): ExperimentMetric =>
            ({
                kind: NodeKind.ExperimentMetric,
                metric_type: ExperimentMetricType.QUANTILE,
                quantile,
                source: { kind: NodeKind.EventsNode, event: 'page_loaded', math_property: 'load_ms' },
            }) as ExperimentMetric

        it.each([
            [0.975, undefined],
            [0.01, undefined],
            [0.99, undefined],
            [0.995, 'Enter a percentile from 1 to 99, with up to one decimal place'],
            [0.005, 'Enter a percentile from 1 to 99, with up to one decimal place'],
            [0, 'Enter a percentile from 1 to 99, with up to one decimal place'],
            [0.9755, 'Enter a percentile from 1 to 99, with up to one decimal place'],
        ])('quantile %s gives %s', (quantile, expected) => {
            expect(getMetricIncompleteReason(quantileMetric(quantile))).toBe(expected)
        })
    })
})

describe('getNiceTickValues', () => {
    it('generates appropriate tick values for different ranges', () => {
        // Small values (< 0.1)
        expect(getNiceTickValues(0.08)).toEqual([-0.08, -0.06, -0.04, -0.02, 0, 0.02, 0.04, 0.06, 0.08])

        // Medium small values (0.1 - 1)
        expect(getNiceTickValues(0.45)).toEqual([-0.4, -0.3, -0.2, -0.1, 0, 0.1, 0.2, 0.3, 0.4])

        // Values around 1
        expect(getNiceTickValues(1.2)).toEqual([-1, -0.5, 0, 0.5, 1])

        // Values around 5
        expect(getNiceTickValues(4.7)).toEqual([-4, -3, -2, -1, 0, 1, 2, 3, 4])

        // Larger values
        expect(getNiceTickValues(8.5)).toEqual([-6, -4, -2, 0, 2, 4, 6])
    })
})

describe('getSessionLinkabilityEventNames', () => {
    const experimentBase = {
        id: 1,
        name: 'test experiment',
        feature_flag_key: 'my-flag',
        exposure_criteria: undefined,
        filters: {},
        metrics: [],
        metrics_secondary: [],
        primary_metrics_ordered_uuids: null,
        secondary_metrics_ordered_uuids: null,
        saved_metrics_ids: [],
        saved_metrics: [],
        parameters: {},
        secondary_metrics: [],
        created_at: null,
        created_by: null,
        updated_at: null,
        user_access_level: AccessControlLevel.Editor,
    }

    it('collects the default exposure event and every plain-event metric step, deduped, across primary, secondary and shared metrics', () => {
        const experiment = {
            ...experimentBase,
            metrics: [
                {
                    kind: NodeKind.ExperimentMetric,
                    metric_type: ExperimentMetricType.FUNNEL,
                    series: [
                        { kind: NodeKind.EventsNode, event: 'step1', name: 'step1' },
                        { kind: NodeKind.ActionsNode, id: 123, name: 'action1' },
                        // "all events" step: no event name, matches recordings unconditionally, so not checked
                        { kind: NodeKind.EventsNode, event: null },
                    ],
                },
            ],
            metrics_secondary: [
                {
                    kind: NodeKind.ExperimentMetric,
                    metric_type: ExperimentMetricType.RATIO,
                    numerator: { kind: NodeKind.EventsNode, event: 'purchase', name: 'purchase' },
                    denominator: { kind: NodeKind.EventsNode, event: '$pageview', name: '$pageview' },
                },
            ],
            saved_metrics: [
                {
                    metadata: { type: 'primary' },
                    query: {
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'purchase', name: 'purchase' },
                    },
                },
            ],
        } satisfies Experiment

        expect(getSessionLinkabilityEventNames(experiment)).toEqual([
            '$feature_flag_called',
            'step1',
            'purchase',
            '$pageview',
        ])
    })

    it('includes a custom exposure event but not a custom exposure action', () => {
        const withEventExposure = {
            ...experimentBase,
            exposure_criteria: {
                exposure_config: {
                    kind: NodeKind.ExperimentEventExposureConfig,
                    event: 'exposure_event',
                    properties: [],
                },
            },
        } satisfies Experiment
        expect(getSessionLinkabilityEventNames(withEventExposure)).toEqual(['exposure_event'])

        const withActionExposure = {
            ...experimentBase,
            exposure_criteria: {
                exposure_config: { kind: NodeKind.ActionsNode, id: 123, name: 'action1' },
            },
        } satisfies Experiment
        expect(getSessionLinkabilityEventNames(withActionExposure)).toEqual([])
    })
})

describe('getFunnelDropoffReason', () => {
    const unlinkable = new Set(['server_side_step'])
    const clientStep = { kind: NodeKind.EventsNode, event: 'client_step' }
    const serverSideStep = { kind: NodeKind.EventsNode, event: 'server_side_step' }
    const warehouseStep = { kind: NodeKind.ExperimentDataWarehouseNode, table_name: 'stripe_charges' }
    const funnelMetric = (series: unknown[]): ExperimentMetric =>
        ({
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.FUNNEL,
            series,
        }) as unknown as ExperimentMetric

    // The exposure event is an experiment funnel's implicit first step, so only the last series
    // step has to be matchable to recordings.
    it.each([
        { case: 'allows a single-step funnel', metric: funnelMetric([clientStep]), expected: null },
        {
            case: 'allows a funnel whose first series step is server-side',
            metric: funnelMetric([serverSideStep, clientStep]),
            expected: null,
        },
        {
            case: 'allows a funnel whose first series step is in the data warehouse',
            metric: funnelMetric([warehouseStep, clientStep]),
            expected: null,
        },
        {
            case: 'refuses a single-step funnel whose only step is server-side',
            metric: funnelMetric([serverSideStep]),
            expected: FUNNEL_SERVER_SIDE_COMPLETION_REASON,
        },
        {
            case: 'refuses a funnel whose last step is in the data warehouse',
            metric: funnelMetric([clientStep, warehouseStep]),
            expected: FUNNEL_DATA_WAREHOUSE_COMPLETION_REASON,
        },
        { case: 'refuses a funnel with no steps', metric: funnelMetric([]), expected: NOT_A_FUNNEL_REASON },
        {
            case: 'refuses a non-funnel metric',
            metric: {
                kind: NodeKind.ExperimentMetric,
                metric_type: ExperimentMetricType.MEAN,
                source: clientStep,
            } as unknown as ExperimentMetric,
            expected: NOT_A_FUNNEL_REASON,
        },
    ])('$case', ({ metric, expected }) => {
        expect(getFunnelDropoffReason(metric, unlinkable)).toBe(expected)
    })
})

describe('checkFeatureFlagEligibility', () => {
    const baseFeatureFlag: FeatureFlagWithV1Config = {
        id: 1,
        key: 'test',
        name: 'Test',
        created_at: '2021-01-01',
        updated_at: '2021-01-01',
        created_by: null,
        is_remote_configuration: false,
        filters: {
            groups: [],
            payloads: {},
            multivariate: null,
        },
        deleted: false,
        archived: false,
        active: true,
        experiment_set: null,
        experiment_set_metadata: null,
        features: null,
        surveys: null,
        can_edit: true,
        tags: [],
        ensure_experience_continuity: null,
        user_access_level: AccessControlLevel.Admin,
        status: 'ACTIVE',
        has_encrypted_payloads: false,
        version: 0,
        last_modified_by: null,
        evaluation_runtime: FeatureFlagEvaluationRuntime.ALL,
        evaluation_contexts: [],
        bucketing_identifier: FeatureFlagBucketingIdentifier.DISTINCT_ID,
    }
    const withVariants = (variantKeys: string[]): FeatureFlagType => ({
        ...baseFeatureFlag,
        filters: {
            ...baseFeatureFlag.filters,
            multivariate: {
                variants: variantKeys.map((key) => ({ key, rollout_percentage: 100 / variantKeys.length })),
            },
        },
    })

    it('throws an error for a remote configuration feature flag (no variants)', () => {
        const featureFlag = { ...baseFeatureFlag, is_remote_configuration: true }
        expect(() => featureFlagEligibleForExperiment(featureFlag)).toThrow(
            'Feature flag must have at least 2 variants (a baseline and at least one test variant).'
        )
    })
    it('throws an error for a feature flag with only one variant', () => {
        expect(() => featureFlagEligibleForExperiment(withVariants(['test']))).toThrow(
            'Feature flag must have at least 2 variants (a baseline and at least one test variant).'
        )
    })
    it('throws an error for a feature flag with more than 20 variants', () => {
        const manyVariants = Array.from({ length: 21 }, (_, i) => `variant-${i}`)
        expect(() => featureFlagEligibleForExperiment(withVariants(manyVariants))).toThrow(
            'Feature flag must have at most 20 variants.'
        )
    })
    it('returns true for a feature flag with exactly 20 variants', () => {
        const maxVariants = Array.from({ length: 20 }, (_, i) => `variant-${i}`)
        expect(featureFlagEligibleForExperiment(withVariants(maxVariants))).toEqual(true)
    })
    it('returns true for a feature flag with control and test variants', () => {
        expect(featureFlagEligibleForExperiment(withVariants(['control', 'test']))).toEqual(true)
    })
    it('returns true for a feature flag without a control variant', () => {
        expect(featureFlagEligibleForExperiment(withVariants(['foobar', 'test']))).toEqual(true)
    })
    it('returns true for a feature flag with control not as the first variant', () => {
        expect(featureFlagEligibleForExperiment(withVariants(['foobar', 'control']))).toEqual(true)
    })

    describe('a flag with rules', () => {
        const experimentRule = (
            id: string,
            variantKeys: string[],
            description?: string
        ): FeatureFlagRulesV2ExperimentRule => ({
            id,
            rule_type: 'experiment',
            description,
            targeting: { properties: [] },
            rollout_percentage: 80,
            on_rollout_miss: 'continue',
            assignment_algorithm: 'sha1_60_v1',
            seed: `seed-${id}`,
            paused: false,
            variants: variantKeys.map((key, index) => ({ key, weight: index === 0 ? 40 : 60, value: index })),
        })
        const release: FeatureFlagRulesV2Rule = {
            id: 'release',
            rule_type: 'targeted_release',
            targeting: { properties: [] },
            value: 1,
        }
        const withRules = (...rules: FeatureFlagRulesV2Rule[]): FeatureFlagType => ({
            ...baseFeatureFlag,
            filters: { version: 2, return_type: 'number', default_value: 0, rules },
        })

        it.each([
            ['an experiment rule with 2 variants', withRules(release, experimentRule('a', ['control', 'test']))],
            [
                'one eligible experiment rule among others',
                withRules(experimentRule('a', ['control']), experimentRule('b', ['control', 'test'])),
            ],
        ])('is eligible with %s', (_, flag) => {
            expect(featureFlagEligibleForExperiment(flag)).toEqual(true)
        })

        it.each([
            ['no experiment rule', withRules(release)],
            ['only an experiment rule with 1 variant', withRules(experimentRule('a', ['control']))],
        ])('is not eligible with %s', (_, flag) => {
            expect(() => featureFlagEligibleForExperiment(flag)).toThrow(
                'Feature flag must have an experiment rule with 2 to 20 variants.'
            )
        })

        it('reads variants from the named rule, else from the first eligible rule', () => {
            const flag = withRules(
                release,
                experimentRule('single', ['only']),
                experimentRule('a', ['control', 'test']),
                experimentRule('b', ['old', 'new'])
            )

            expect(getFlagVariants(flag, 'b')).toEqual([
                { key: 'old', rollout_percentage: 40 },
                { key: 'new', rollout_percentage: 60 },
            ])
            expect(getFlagVariants(flag).map(({ key }) => key)).toEqual(['control', 'test'])
            expect(getFlagVariants(flag, 'missing')).toEqual([])
        })

        it('reads the variants of a saved experiment from its rule', () => {
            const flag = withRules(experimentRule('a', ['control', 'test']), experimentRule('b', ['old', 'new']))

            const variants = getExperimentVariants({
                feature_flag: { ...flag, id: 1, team_id: 1 },
                feature_flag_rule_id: 'b',
            })

            expect(variants.map(({ key }) => key)).toEqual(['old', 'new'])
        })

        it('links the experiment rule the experiment runs on, and no rule for a flag without rules', () => {
            const flag = withRules(experimentRule('a', ['control', 'test']), experimentRule('b', ['old', 'new']))

            expect(linkedFlagConfig(flag, 'b')).toEqual({
                feature_flag_key: 'test',
                variants: [
                    { key: 'old', rollout_percentage: 40 },
                    { key: 'new', rollout_percentage: 60 },
                ],
                feature_flag_rule_id: 'b',
            })
            expect(linkedFlagConfig(flag).feature_flag_rule_id).toEqual('a')
            expect(linkedFlagConfig(withVariants(['control', 'test']))).toEqual({
                feature_flag_key: 'test',
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
                feature_flag_rule_id: null,
            })
        })

        describe('rules that experiments already run on', () => {
            const withExperiments = (
                flag: FeatureFlagType,
                experiments: { id: number; name: string; feature_flag_rule_id: string | null }[]
            ): FeatureFlagType => ({
                ...flag,
                experiment_set_metadata: experiments.map((experiment) => ({ ...experiment, is_running: false })),
            })
            const twoRules = withRules(experimentRule('a', ['control', 'test']), experimentRule('b', ['old', 'new']))

            it('links the first rule that no experiment runs on', () => {
                const flag = withExperiments(twoRules, [{ id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' }])

                expect(linkedFlagConfig(flag).feature_flag_rule_id).toEqual('b')
                expect(experimentRuleError(flag)).toBeNull()
            })

            it.each([
                ['no experiment runs on a rule', [], 'a', null],
                [
                    'the picked rule has an experiment and another is free',
                    [{ id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' }],
                    'a',
                    'Used by the experiment "Pro plan". Pick another rule.',
                ],
                [
                    'every rule has an experiment',
                    [
                        { id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' },
                        { id: 31, name: 'Everyone else', feature_flag_rule_id: 'b' },
                    ],
                    null,
                    'Every experiment rule of this flag that can run an experiment already has one. Add an experiment rule to the flag, or pick another flag.',
                ],
                [
                    'the picked rule is no longer on the flag',
                    [],
                    'removed-rule',
                    'This rule is no longer on the flag. Pick another rule.',
                ],
                [
                    'an experiment on the flag runs on no rule',
                    [{ id: 30, name: 'Legacy', feature_flag_rule_id: null }],
                    'a',
                    null,
                ],
            ])('explains the rule when %s', (_, experiments, ruleId, expected) => {
                expect(experimentRuleError(withExperiments(twoRules, experiments), ruleId)).toEqual(expected)
            })

            it.each([
                [
                    'no rule has enough variants',
                    withRules(experimentRule('a', ['control'])),
                    'No experiment rule of this flag has 2 to 20 variants. Change the variants of a rule, or pick another flag.',
                ],
                [
                    'the only rule with enough variants has an experiment',
                    withExperiments(withRules(experimentRule('a', ['control']), experimentRule('b', ['old', 'new'])), [
                        { id: 31, name: 'Everyone else', feature_flag_rule_id: 'b' },
                    ]),
                    'Every experiment rule of this flag that can run an experiment already has one. Add an experiment rule to the flag, or pick another flag.',
                ],
            ])('says why no rule is free when %s', (_, flag, expected) => {
                expect(experimentRuleError(flag)).toEqual(expected)
            })

            it.each([
                ['a rule is free', [{ id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' }], true],
                [
                    'every rule has an experiment',
                    [
                        { id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' },
                        { id: 31, name: 'Everyone else', feature_flag_rule_id: 'b' },
                    ],
                    false,
                ],
            ])('can start another experiment on the flag when %s', (_, experiments, expected) => {
                expect(hasFreeExperimentRule(withExperiments(twoRules, experiments))).toEqual(expected)
            })

            it('has no free rule on a flag without rules', () => {
                expect(hasFreeExperimentRule(withVariants(['control', 'test']))).toEqual(false)
            })

            it('has no rule error for a flag without rules', () => {
                expect(experimentRuleError(withVariants(['control', 'test']))).toBeNull()
            })

            it('still counts a flag whose rules all have experiments as eligible', () => {
                const flag = withExperiments(twoRules, [
                    { id: 30, name: 'Pro plan', feature_flag_rule_id: 'a' },
                    { id: 31, name: 'Everyone else', feature_flag_rule_id: 'b' },
                ])

                expect(featureFlagEligibleForExperiment(flag)).toEqual(true)
            })
        })
    })
})

describe('getBaselineVariantKey', () => {
    const experimentWith = (variantKeys: string[], baselineVariantKey?: string): Partial<Experiment> =>
        ({
            stats_config: baselineVariantKey ? { baseline_variant_key: baselineVariantKey } : {},
            feature_flag: {
                filters: {
                    multivariate: { variants: variantKeys.map((key) => ({ key, rollout_percentage: 50 })) },
                },
            },
        }) as unknown as Partial<Experiment>

    it.each([
        ['the configured baseline_variant_key', experimentWith(['variant-a', 'variant-b'], 'variant-b'), 'variant-b'],
        ['control when present and unconfigured', experimentWith(['variant-a', 'control']), 'control'],
        [
            'the first variant when control-less and unconfigured',
            experimentWith(['variant-a', 'variant-b']),
            'variant-a',
        ],
    ])('resolves %s', (_name, experiment, expected) => {
        expect(getBaselineVariantKey(experiment)).toEqual(expected)
    })
})

describe('exposure config series', () => {
    const viewedFilter: EventPropertyFilter = {
        key: '$feature_flag_response',
        value: ['test'],
        operator: PropertyOperator.Exact,
        type: PropertyFilterType.Event,
    }
    const eventConfig: ExperimentEventExposureConfig = {
        kind: NodeKind.ExperimentEventExposureConfig,
        event: '$feature_flag_called',
        properties: [viewedFilter],
    }
    const actionConfig: ExperimentExposureConfig = {
        kind: NodeKind.ActionsNode,
        id: 7,
        name: 'Signed up',
        properties: [],
    }

    beforeEach(() => {
        initKeaTests()
    })

    it.each<[string, ExperimentExposureConfig, (logic: ReturnType<typeof entityFilterLogic.build>) => void, any]>([
        [
            'clearing the exposure event filters',
            eventConfig,
            (logic) => logic.actions.updateSeriesProperties(0, []),
            { kind: NodeKind.ExperimentEventExposureConfig, event: '$feature_flag_called', properties: [] },
        ],
        [
            'picking an action for an event',
            eventConfig,
            (logic) => logic.actions.updateSeriesEntity(0, { kind: NodeKind.ActionsNode, key: 42, name: 'Bought' }),
            { kind: NodeKind.ActionsNode, id: 42, name: 'Bought', properties: [viewedFilter] },
        ],
        [
            'picking an event for an action',
            actionConfig,
            (logic) =>
                logic.actions.updateSeriesEntity(0, { kind: NodeKind.EventsNode, key: 'viewed', name: 'viewed' }),
            { kind: NodeKind.ExperimentEventExposureConfig, event: 'viewed', properties: [] },
        ],
        ['removing the exposure event', eventConfig, (logic) => logic.actions.removeSeries(0), undefined],
    ])('stores the config the picker emits after %s', (_label, config, edit, expected) => {
        const onChange = jest.fn()
        const logic = entityFilterLogic({
            series: exposureConfigToSeries(config),
            onChange,
            typeKey: 'experiment-exposure-config',
        })
        logic.mount()

        edit(logic)

        expect(seriesToExposureConfig(onChange.mock.lastCall[0])).toEqual(expected)
    })

    it('gives no config for a warehouse table', () => {
        expect(
            seriesToExposureConfig([
                { kind: NodeKind.DataWarehouseNode, id: 'invoices', table_name: 'invoices', name: 'invoices' } as any,
            ])
        ).toBeUndefined()
    })
})

describe('isLegacyExperimentQuery', () => {
    it('returns true for ExperimentTrendsQuery', () => {
        const query = {
            kind: NodeKind.ExperimentTrendsQuery,
            count_query: {
                kind: NodeKind.TrendsQuery,
                series: [],
            },
        }
        expect(isLegacyExperimentQuery(query)).toBe(true)
    })

    it('returns true for ExperimentFunnelsQuery', () => {
        const query = {
            kind: NodeKind.ExperimentFunnelsQuery,
            funnels_query: {
                kind: NodeKind.FunnelsQuery,
                series: [],
            },
        }
        expect(isLegacyExperimentQuery(query)).toBe(true)
    })

    it('returns false for ExperimentMetric', () => {
        const query = {
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.MEAN,
            source: {
                kind: NodeKind.EventsNode,
                event: 'test',
            },
        }
        expect(isLegacyExperimentQuery(query)).toBe(false)
    })

    it('returns false for null/undefined', () => {
        expect(isLegacyExperimentQuery(null)).toBe(false)
        expect(isLegacyExperimentQuery(undefined)).toBe(false)
    })

    it('returns false for non-object values', () => {
        expect(isLegacyExperimentQuery('string')).toBe(false)
        expect(isLegacyExperimentQuery(123)).toBe(false)
    })
})

describe('hasLegacyMetrics', () => {
    it('returns true if experiment has legacy metrics', () => {
        const experiment = {
            ...experimentJson,
            metrics: [
                {
                    kind: NodeKind.ExperimentTrendsQuery,
                    count_query: { kind: NodeKind.TrendsQuery, series: [] },
                },
            ],
            metrics_secondary: [],
            saved_metrics: [],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(true)
    })

    it('returns true if experiment has legacy secondary metrics', () => {
        const experiment = {
            ...experimentJson,
            metrics: [],
            metrics_secondary: [
                {
                    kind: NodeKind.ExperimentFunnelsQuery,
                    funnels_query: { kind: NodeKind.FunnelsQuery, series: [] },
                },
            ],
            saved_metrics: [],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(true)
    })

    it('returns true if experiment has legacy saved metrics', () => {
        const experiment = {
            ...experimentJson,
            metrics: [],
            metrics_secondary: [],
            saved_metrics: [
                {
                    query: {
                        kind: NodeKind.ExperimentTrendsQuery,
                        count_query: { kind: NodeKind.TrendsQuery, series: [] },
                    },
                },
            ],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(true)
    })

    it('returns false if experiment has no legacy metrics', () => {
        const experiment = {
            ...experimentJson,
            metrics: [
                {
                    kind: NodeKind.ExperimentMetric,
                    metric_type: ExperimentMetricType.MEAN,
                    source: { kind: NodeKind.EventsNode, event: 'test' },
                },
            ],
            metrics_secondary: [],
            saved_metrics: [],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(false)
    })

    it('returns false if experiment has no metrics', () => {
        const experiment = {
            ...experimentJson,
            metrics: [],
            metrics_secondary: [],
            saved_metrics: [],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(false)
    })

    it('returns false if shared metrics contain no legacy queries', () => {
        const experiment = {
            ...experimentJson,
            metrics: [],
            metrics_secondary: [],
            saved_metrics: [
                {
                    query: {
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'test' },
                    },
                },
            ],
        } as unknown as Experiment

        expect(isLegacyExperiment(experiment)).toBe(false)
    })
})

describe('metricResults over inline and shared metrics', () => {
    const baseExperiment = {
        ...experimentJson,
        metrics: [],
        metrics_secondary: [],
        saved_metrics: [],
        primary_metrics_ordered_uuids: [],
        secondary_metrics_ordered_uuids: [],
    } as unknown as Experiment

    const mockResult = (data: Record<string, any>): CachedNewExperimentQueryResponse =>
        data as CachedNewExperimentQueryResponse

    describe('inline metrics', () => {
        it('returns inline metrics with their results and errors', () => {
            const experiment = {
                ...baseExperiment,
                metrics: [
                    {
                        uuid: 'metric-1',
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'test' },
                    },
                ] as unknown as ExperimentMetric[],
                primary_metrics_ordered_uuids: ['metric-1'],
            }

            const results = [mockResult({ result: 'data1' })]
            const errors = [null]

            const ordered = metricResults(experiment)(results, errors, 'primary')

            expect(ordered).toHaveLength(1)
            expect(ordered[0].metric.uuid).toBe('metric-1')
            expect(ordered[0].result).toEqual({ result: 'data1' })
            expect(ordered[0].error).toBeNull()
        })

        it('handles multiple inline metrics in ordered array', () => {
            const experiment = {
                ...baseExperiment,
                metrics: [
                    {
                        uuid: 'metric-1',
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'test1' },
                    },
                    {
                        uuid: 'metric-2',
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'test2' },
                    },
                ] as unknown as ExperimentMetric[],
                primary_metrics_ordered_uuids: ['metric-2', 'metric-1'],
            }

            const results = [mockResult({ result: 'data1' }), mockResult({ result: 'data2' })]
            const errors = [null, null]

            const ordered = metricResults(experiment)(results, errors, 'primary')

            expect(ordered).toHaveLength(2)
            expect(ordered[0].metric.uuid).toBe('metric-2')
            expect(ordered[0].displayIndex).toBe(0)
            expect(ordered[1].metric.uuid).toBe('metric-1')
            expect(ordered[1].displayIndex).toBe(1)
        })
    })

    describe('shared metrics', () => {
        it('enriches shared metrics with name and flags', () => {
            const experiment = {
                ...baseExperiment,
                saved_metrics: [
                    {
                        saved_metric: 123,
                        name: 'Shared Metric',
                        query: {
                            uuid: 'shared-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: 'test' },
                        },
                        metadata: { type: 'primary' },
                    },
                ],
                primary_metrics_ordered_uuids: ['shared-uuid'],
            }

            const results = [mockResult({ result: 'shared-data' })]
            const errors = [null]

            const ordered = metricResults(experiment)(results, errors, 'primary')

            expect(ordered).toHaveLength(1)
            expect(ordered[0].metric.uuid).toBe('shared-uuid')
            expect(ordered[0].metric.name).toBe('Shared Metric')
            expect(ordered[0].metric.sharedMetricId).toBe(123)
            expect(ordered[0].metric.isSharedMetric).toBe(true)
        })

        it('filters shared metrics by type (primary vs secondary)', () => {
            const experiment = {
                ...baseExperiment,
                saved_metrics: [
                    {
                        saved_metric: 1,
                        name: 'Primary Shared',
                        query: {
                            uuid: 'primary-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: 'test1' },
                        },
                        metadata: { type: 'primary' },
                    },
                    {
                        saved_metric: 2,
                        name: 'Secondary Shared',
                        query: {
                            uuid: 'secondary-uuid',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: 'test2' },
                        },
                        metadata: { type: 'secondary' },
                    },
                ],
                primary_metrics_ordered_uuids: ['primary-uuid'],
                secondary_metrics_ordered_uuids: ['secondary-uuid'],
            }

            const primaryResults = [mockResult({ result: 'primary-data' })]
            const secondaryResults = [mockResult({ result: 'secondary-data' })]

            const primaryOrdered = metricResults(experiment)(primaryResults, [null], 'primary')
            const secondaryOrdered = metricResults(experiment)(secondaryResults, [null], 'secondary')

            expect(primaryOrdered).toHaveLength(1)
            expect(primaryOrdered[0].metric.uuid).toBe('primary-uuid')

            expect(secondaryOrdered).toHaveLength(1)
            expect(secondaryOrdered[0].metric.uuid).toBe('secondary-uuid')
        })
    })

    describe('mixed inline and shared metrics', () => {
        it('combines inline and shared metrics in correct order', () => {
            const experiment = {
                ...baseExperiment,
                metrics: [
                    {
                        uuid: 'inline-1',
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'inline' },
                    },
                ] as unknown as ExperimentMetric[],
                saved_metrics: [
                    {
                        saved_metric: 123,
                        name: 'Shared',
                        query: {
                            uuid: 'shared-1',
                            kind: NodeKind.ExperimentMetric,
                            metric_type: ExperimentMetricType.MEAN,
                            source: { kind: NodeKind.EventsNode, event: 'shared' },
                        },
                        metadata: { type: 'primary' },
                    },
                ],
                primary_metrics_ordered_uuids: ['shared-1', 'inline-1'],
            }

            const results = [mockResult({ result: 'inline-data' }), mockResult({ result: 'shared-data' })]
            const errors = [null, null]

            const ordered = metricResults(experiment)(results, errors, 'primary')

            expect(ordered).toHaveLength(2)
            expect(ordered[0].metric.uuid).toBe('shared-1')
            expect(ordered[0].metric.isSharedMetric).toBe(true)
            expect(ordered[1].metric.uuid).toBe('inline-1')
            expect(ordered[1].metric.isSharedMetric).toBeUndefined()
        })
    })

    describe('edge cases', () => {
        it('returns empty array when no metrics exist', () => {
            const experiment = {
                ...baseExperiment,
                primary_metrics_ordered_uuids: [],
            }

            const ordered = metricResults(experiment)([], [], 'primary')

            expect(ordered).toEqual([])
        })

        it('tracks metricIndex for retry functionality', () => {
            const experiment = {
                ...baseExperiment,
                metrics: [
                    {
                        uuid: 'metric-1',
                        kind: NodeKind.ExperimentMetric,
                        metric_type: ExperimentMetricType.MEAN,
                        source: { kind: NodeKind.EventsNode, event: 'test' },
                    },
                ] as unknown as ExperimentMetric[],
                primary_metrics_ordered_uuids: ['metric-1'],
            }

            const ordered = metricResults(experiment)([mockResult({})], [null], 'primary')

            expect(ordered[0].metricIndex).toBe(0)
        })
    })
})

describe('getDisplayOrderedIndices', () => {
    it.each([
        ['null orderedUuids — identity order', [{ uuid: 'a' }, { uuid: 'b' }, { uuid: 'c' }], null, [0, 1, 2]],
        ['undefined orderedUuids — identity order', [{ uuid: 'a' }, { uuid: 'b' }], undefined, [0, 1]],
        ['empty orderedUuids — identity order', [{ uuid: 'a' }, { uuid: 'b' }], [], [0, 1]],
        ['reorders by orderedUuids', [{ uuid: 'a' }, { uuid: 'b' }, { uuid: 'c' }], ['c', 'a', 'b'], [2, 0, 1]],
        [
            'appends missing metrics at end',
            [{ uuid: 'a' }, { uuid: 'b' }, { uuid: 'c' }, { uuid: 'd' }],
            ['c', 'a'],
            [2, 0, 1, 3],
        ],
        ['ignores uuids not in metrics', [{ uuid: 'a' }, { uuid: 'b' }], ['x', 'b', 'y', 'a'], [1, 0]],
        ['handles metrics without uuids', [{ uuid: 'a' }, {}, { uuid: 'c' }], ['c', 'a'], [2, 0, 1]],
    ])('%s', (_desc, metrics, orderedUuids, expected) => {
        expect(getDisplayOrderedIndices(metrics, orderedUuids)).toEqual(expected)
    })

    it('returns all indices exactly once', () => {
        const metrics = [{ uuid: 'a' }, { uuid: 'b' }, { uuid: 'c' }, { uuid: 'd' }, { uuid: 'e' }]
        expect(getDisplayOrderedIndices(metrics, ['d', 'b']).sort()).toEqual([0, 1, 2, 3, 4])
    })
})

describe('metricResults', () => {
    const baseExperiment = {
        ...experimentJson,
        metrics: [],
        metrics_secondary: [],
        saved_metrics: [],
        primary_metrics_ordered_uuids: [],
        secondary_metrics_ordered_uuids: [],
    } as unknown as Experiment

    const mockResult = (data: Record<string, any>): CachedNewExperimentQueryResponse =>
        data as CachedNewExperimentQueryResponse

    const inlineMetric = (uuid: string, event: string): ExperimentMetric =>
        ({
            uuid,
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.MEAN,
            source: { kind: NodeKind.EventsNode, event },
        }) as unknown as ExperimentMetric

    it('returns an empty array when the experiment has no metrics', () => {
        expect(metricResults(baseExperiment)([], [], 'primary')).toEqual([])
    })

    it.each([
        {
            name: 'a null ordering renders the stored order',
            ordering: null,
            expectedIndexes: [0, 1, 2],
        },
        {
            name: 'an ordering with a stale uuid and a missing metric renders the listed metric first, the rest after',
            ordering: ['metric-3', 'stale-uuid'],
            expectedIndexes: [2, 0, 1],
        },
    ])('$name', ({ ordering, expectedIndexes }) => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('metric-1', 'a'), inlineMetric('metric-2', 'b'), inlineMetric('metric-3', 'c')],
            primary_metrics_ordered_uuids: ordering,
        }
        const results = [
            mockResult({ result: 'data1' }),
            mockResult({ result: 'data2' }),
            mockResult({ result: 'data3' }),
        ]

        const ordered = metricResults(experiment)(results, [null, null, null], 'primary')

        expect(ordered.map((o) => o.metricIndex)).toEqual(expectedIndexes)
        // Results stay paired with their metric by original position, whatever the display order.
        expect(ordered.map((o) => o.result)).toEqual(expectedIndexes.map((index) => results[index]))
    })

    it('zips inline metrics with their results and errors', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('metric-1', 'test')],
            primary_metrics_ordered_uuids: ['metric-1'],
        }

        const ordered = metricResults(experiment)([mockResult({ result: 'data1' })], [null], 'primary')

        expect(ordered).toEqual([
            {
                metric: expect.objectContaining({ uuid: 'metric-1' }),
                result: { result: 'data1' },
                error: null,
                displayIndex: 0,
                metricIndex: 0,
            },
        ])
    })

    it('respects the display ordering, not the metric array order', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('metric-1', 'test1'), inlineMetric('metric-2', 'test2')],
            primary_metrics_ordered_uuids: ['metric-2', 'metric-1'],
        }

        const ordered = metricResults(experiment)(
            [mockResult({ result: 'data1' }), mockResult({ result: 'data2' })],
            [null, null],
            'primary'
        )

        expect(ordered.map((o) => o.metric.uuid)).toEqual(['metric-2', 'metric-1'])
        // displayIndex follows the ordering; metricIndex stays the original array position
        expect(ordered.map((o) => o.displayIndex)).toEqual([0, 1])
        expect(ordered.map((o) => o.metricIndex)).toEqual([1, 0])
        // results map by uuid, so metric-2 keeps data2 despite being shown first
        expect(ordered.map((o) => o.result)).toEqual([{ result: 'data2' }, { result: 'data1' }])
    })

    const savedQuery = {
        uuid: 'shared-uuid',
        kind: NodeKind.ExperimentMetric,
        metric_type: ExperimentMetricType.MEAN,
        source: { kind: NodeKind.EventsNode, event: 'test' },
    }
    const effectiveQuery = {
        ...savedQuery,
        breakdownFilter: { breakdown_limit: 20, breakdowns: [{ property: '$browser', type: 'event' }] },
        fingerprint: 'effective-fingerprint',
    }

    it.each([
        ['the effective query the API resolved', { effective_query: effectiveQuery }, effectiveQuery],
        ['the saved query of a legacy shared metric', { effective_query: null }, savedQuery],
        ['the saved query when the API predates effective_query', {}, savedQuery],
        ['an empty metric when the link carries no query', { query: undefined }, {}],
    ])('shows and queries a shared metric with %s', (_name, effectiveQueryField, expectedQuery) => {
        const experiment = {
            ...baseExperiment,
            saved_metrics: [
                {
                    saved_metric: 123,
                    name: 'Shared Metric',
                    query: savedQuery,
                    metadata: { type: 'primary', breakdowns: [{ property: '$browser', type: 'event' }] },
                    ...effectiveQueryField,
                },
            ],
            primary_metrics_ordered_uuids: ['shared-uuid'],
        }

        const ordered = metricResults(experiment)([mockResult({})], [null], 'primary')

        expect(ordered[0].metric).toEqual({
            ...expectedQuery,
            name: 'Shared Metric',
            sharedMetricId: 123,
            isSharedMetric: true,
        })
        expect(
            sharedMetricsToExperimentMetrics(experiment.saved_metrics as unknown as ExperimentSavedMetric[], 'primary')
        ).toEqual([expectedQuery])
    })

    it('only includes shared metrics whose metadata type matches', () => {
        const experiment = {
            ...baseExperiment,
            saved_metrics: [
                {
                    saved_metric: 1,
                    name: 'Primary Shared',
                    query: { uuid: 'p-uuid', kind: NodeKind.ExperimentMetric, source: {} },
                    metadata: { type: 'primary' },
                },
                {
                    saved_metric: 2,
                    name: 'Secondary Shared',
                    query: { uuid: 's-uuid', kind: NodeKind.ExperimentMetric, source: {} },
                    metadata: { type: 'secondary' },
                },
            ],
            primary_metrics_ordered_uuids: ['p-uuid'],
            secondary_metrics_ordered_uuids: ['s-uuid'],
        }

        const zip = metricResults(experiment)
        expect(zip([mockResult({ r: 1 })], [null], 'primary').map((o) => o.metric.uuid)).toEqual(['p-uuid'])
        expect(zip([mockResult({ r: 2 })], [null], 'secondary').map((o) => o.metric.uuid)).toEqual(['s-uuid'])
    })

    it('keeps a metric without a uuid, after the ordered ones', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [
                { kind: NodeKind.ExperimentMetric, source: {} } as unknown as ExperimentMetric, // no uuid
                inlineMetric('metric-2', 'test'),
            ],
            primary_metrics_ordered_uuids: ['metric-2'],
        }

        const ordered = metricResults(experiment)(
            [mockResult({ result: 'data1' }), mockResult({ result: 'data2' })],
            [null, null],
            'primary'
        )

        expect(ordered.map((o) => o.metric.uuid)).toEqual(['metric-2', undefined])
        expect(ordered.map((o) => o.result)).toEqual([{ result: 'data2' }, { result: 'data1' }])
        expect(ordered.map((o) => o.metricIndex)).toEqual([1, 0])
    })

    it('yields undefined result/error when the arrays are shorter than the metric list', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('metric-1', 'test')],
            primary_metrics_ordered_uuids: ['metric-1'],
        }

        const ordered = metricResults(experiment)([], [], 'primary')

        expect(ordered).toHaveLength(1)
        expect(ordered[0].result).toBeUndefined()
        expect(ordered[0].error).toBeUndefined()
    })

    it('surfaces a per-metric error alongside its metric', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('metric-1', 'test')],
            primary_metrics_ordered_uuids: ['metric-1'],
        }
        const error = { detail: 'boom' }

        const ordered = metricResults(experiment)([mockResult({})], [error], 'primary')

        expect(ordered[0].error).toBe(error)
    })

    it('can be bound once and reused for primary and secondary (currying)', () => {
        const experiment = {
            ...baseExperiment,
            metrics: [inlineMetric('p-1', 'p')],
            metrics_secondary: [inlineMetric('s-1', 's')],
            primary_metrics_ordered_uuids: ['p-1'],
            secondary_metrics_ordered_uuids: ['s-1'],
        }

        const zip = metricResults(experiment)
        const primary = zip([mockResult({ result: 'p' })], [null], 'primary')
        const secondary = zip([mockResult({ result: 's' })], [null], 'secondary')

        expect(primary.map((o) => o.metric.uuid)).toEqual(['p-1'])
        expect(secondary.map((o) => o.metric.uuid)).toEqual(['s-1'])
    })
})

describe('getEventCountQuery', () => {
    it('includes product analytics tags in the query', () => {
        const metric: ExperimentMetric = {
            uuid: 'test-metric',
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.MEAN,
            source: {
                kind: NodeKind.EventsNode,
                event: '$pageview',
                name: 'Pageview',
            },
        }

        const query = getEventCountQuery(metric, true)

        expect(query).not.toBeNull()
        expect(query?.tags).toEqual({ productKey: ProductKey.PRODUCT_ANALYTICS })
    })

    it('drops evaluation pass markers, which only the experiment results query can resolve', () => {
        const promptFilter = {
            key: '$ai_prompt_name',
            type: PropertyFilterType.Event,
            operator: PropertyOperator.Exact,
            value: 'p',
        } as const
        const passed: EventsNode = {
            kind: NodeKind.EventsNode,
            event: '$ai_evaluation',
            properties: [promptFilter, { key: 'aiEvaluationPassed()', type: PropertyFilterType.HogQL }],
        }
        const ratio: ExperimentMetric = {
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.RATIO,
            numerator: passed,
            denominator: { kind: NodeKind.EventsNode, event: '$ai_evaluation' },
        }
        const funnel: ExperimentMetric = {
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.FUNNEL,
            series: [passed],
        }

        expect(getEventCountQuery(ratio, true)?.series[0].properties).toEqual([promptFilter])
        expect(getEventCountQuery(funnel, true)?.series[0].properties).toEqual([promptFilter])
    })

    it('returns null when series is empty', () => {
        const metric: ExperimentMetric = {
            uuid: 'test-metric',
            kind: NodeKind.ExperimentMetric,
            metric_type: ExperimentMetricType.MEAN,
        } as ExperimentMetric

        const query = getEventCountQuery(metric, true)

        expect(query).toBeNull()
    })
})

describe('toExperimentWritePayload', () => {
    const featureFlagConfig = {
        filters: {
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 60 },
                    { key: 'test', name: 'Test', rollout_percentage: 40 },
                ],
            },
            groups: [{ properties: [], rollout_percentage: 80 }],
            aggregation_group_type_index: 1,
            payloads: { test: '"v1"' },
        },
        ensure_experience_continuity: false,
    }
    const experiment = {
        name: 'test',
        // A read projection echoed back on the object; must not travel to the API.
        feature_flag: { id: 456, key: 'test-flag' },
        feature_flag_config: featureFlagConfig,
        parameters: { variant_notes: { control: 'baseline' } },
    } as unknown as Experiment

    it('moves the draft flag config into the feature_flag field and drops the echoed flag', () => {
        expect(toExperimentWritePayload(experiment)).toEqual({
            name: 'test',
            parameters: { variant_notes: { control: 'baseline' } },
            feature_flag: featureFlagConfig,
        })
    })

    it('omits flag config entirely when linking a pre-existing flag', () => {
        expect(toExperimentWritePayload(experiment, { omitFlagConfig: true })).toEqual({
            name: 'test',
            parameters: { variant_notes: { control: 'baseline' } },
        })
    })

    it('sends no feature_flag object when there is no draft flag config', () => {
        expect(toExperimentWritePayload({ parameters: { variant_notes: {} } } as unknown as Experiment)).toEqual({
            parameters: { variant_notes: {} },
        })
    })
})

describe('toConcurrencyPayload', () => {
    const unmodified = {
        id: 7,
        version: 4,
        metrics: [{ uuid: 'm1' }],
        metrics_secondary: [],
        saved_metrics: [{ saved_metric: 11, metadata: { type: 'secondary' } }],
        start_date: '2026-07-02T23:10:00Z',
        end_date: null,
        name: 'Checkout test',
        description: 'Original description',
        exposure_criteria: { filterTestAccounts: true },
        stats_config: { method: 'bayesian' },
        running_time_calculation: { recommended_running_time: 12 },
        holdout_id: 5,
        conclusion: null,
        conclusion_comment: null,
        parameters: {},
        excluded_variants: [],
        only_count_matured_users: false,
    } as unknown as Experiment

    it('sends the version plus metric collections and scalar bases for server-side three-way merge', () => {
        const payload = toConcurrencyPayload(unmodified)

        expect(payload.version).toEqual(4)
        expect(payload.original_experiment).toEqual(
            expect.objectContaining({
                metrics: unmodified.metrics,
                metrics_secondary: [],
                saved_metrics_ids: [{ id: 11, metadata: { type: 'secondary' } }],
                name: 'Checkout test',
                description: 'Original description',
                start_date: '2026-07-02T23:10:00Z',
                end_date: null,
                exposure_criteria: { filterTestAccounts: true },
                stats_config: { method: 'bayesian' },
                running_time_calculation: { recommended_running_time: 12 },
                holdout_id: 5,
            })
        )
    })

    it('sends explicit nulls for absent scalar bases so the server can tell "empty" from "unknown"', () => {
        // An undefined base is dropped by JSON serialization; the server then falls back to
        // rejecting any change to that field, which is exactly the over-rejection being fixed.
        const payload = toConcurrencyPayload({
            ...unmodified,
            start_date: undefined,
            holdout_id: undefined,
            exposure_criteria: undefined,
        } as unknown as Experiment)

        expect(payload.original_experiment?.start_date).toBeNull()
        expect(payload.original_experiment?.holdout_id).toBeNull()
        expect(payload.original_experiment?.exposure_criteria).toBeNull()
    })
})

describe('withoutProjectedFlagConfig', () => {
    it('drops the flag config the read projection adds and keeps the experiment-owned keys', () => {
        const parameters = {
            variant_notes: { control: 'baseline copy' },
            custom_exposure_filter: { events: [] },
            feature_flag_variants: [{ key: 'control', rollout_percentage: 50 }],
            rollout_percentage: 100,
            aggregation_group_type_index: 0,
            feature_flag_payloads: { control: '{}' },
            ensure_experience_continuity: true,
        } as unknown as Experiment['parameters']

        expect(withoutProjectedFlagConfig(parameters)).toEqual({
            variant_notes: { control: 'baseline copy' },
            custom_exposure_filter: { events: [] },
        })
    })
})
