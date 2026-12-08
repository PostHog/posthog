import type { ExperimentMetricResult, ExperimentMetricResultRow } from './ExperimentResultsView'
import type { ExperimentData, ExperimentListData, ExperimentResultsData } from './index'

export const runningExperiment: ExperimentData = {
    id: 1,
    name: 'Onboarding flow v2',
    type: 'product',
    description: 'Test whether a simplified onboarding increases activation rates.',
    feature_flag_key: 'onboarding-v2-experiment',
    status: 'running',
    start_date: '2025-11-01T10:00:00Z',
    created_at: '2025-10-28T09:00:00Z',
    feature_flag: {
        id: 101,
        key: 'onboarding-v2-experiment',
        filters: {
            groups: [{ rollout_percentage: 100 }],
            multivariate: {
                variants: [
                    { key: 'control', name: 'Current flow', rollout_percentage: 50 },
                    { key: 'test', name: 'Simplified flow', rollout_percentage: 50 },
                ],
            },
        },
    },
    metrics: [{ kind: 'primary', event: 'user_activated', math: 'total' }],
    _posthogUrl: 'https://us.posthog.com/project/1/experiments/1',
}

export const completedExperiment: ExperimentData = {
    id: 2,
    name: 'Pricing page CTA',
    type: 'web',
    description: 'Which CTA copy drives more upgrades?',
    feature_flag_key: 'pricing-cta-test',
    status: 'stopped',
    start_date: '2025-09-01T10:00:00Z',
    end_date: '2025-10-01T10:00:00Z',
    created_at: '2025-08-28T09:00:00Z',
    feature_flag: {
        id: 102,
        key: 'pricing-cta-test',
        filters: {
            groups: [{ rollout_percentage: 100 }],
            multivariate: {
                variants: [
                    { key: 'control', name: 'Get started', rollout_percentage: 34 },
                    { key: 'test-a', name: 'Start free trial', rollout_percentage: 33 },
                    { key: 'test-b', name: 'Try it now', rollout_percentage: 33 },
                ],
            },
        },
    },
    conclusion: 'significant',
    conclusion_comment: 'test-a outperformed control by 12% on conversion rate.',
    _posthogUrl: 'https://us.posthog.com/project/1/experiments/2',
}

export const draftExperiment: ExperimentData = {
    id: 3,
    name: 'Dark mode default',
    description: 'Should new users default to dark mode?',
    feature_flag_key: 'dark-mode-default',
    status: 'draft',
    created_at: '2025-12-01T09:00:00Z',
    feature_flag: {
        id: 103,
        key: 'dark-mode-default',
        filters: {
            groups: [{ rollout_percentage: 100 }],
            multivariate: {
                variants: [
                    { key: 'control', rollout_percentage: 50 },
                    { key: 'test', rollout_percentage: 50 },
                ],
            },
        },
    },
}

export const sampleListData: ExperimentListData = {
    count: 3,
    results: [runningExperiment, completedExperiment, draftExperiment],
    _posthogUrl: 'https://us.posthog.com/project/1/experiments',
}

export const frequentistResults: ExperimentResultsData = {
    id: 'a4e1f2c3-0000-4000-8000-000000000001',
    experiment_id: 2,
    status: 'completed',
    total_metrics: 2,
    completed_metrics: 2,
    failed_metrics: 0,
    created_at: '2025-11-14T09:00:00Z',
    completed_at: '2025-11-14T09:05:00Z',
    query_to: '2025-11-14T09:00:00Z',
    result_source: 'recalculation',
    active_run: null,
    results: [
        {
            metric_uuid: 'b7c2d1e0-0000-4000-8000-000000000010',
            status: 'completed',
            result: {
                baseline: {
                    key: 'control',
                    number_of_samples: 5200,
                    sum: 312,
                    sum_squares: 312,
                    step_counts: [312],
                },
                variant_results: [
                    {
                        key: 'test-a',
                        method: 'frequentist',
                        number_of_samples: 5100,
                        sum: 410,
                        sum_squares: 410,
                        step_counts: [410],
                        p_value: 0.003,
                        significant: true,
                        confidence_interval: [0.011, 0.049],
                    },
                    {
                        key: 'test-b',
                        method: 'frequentist',
                        number_of_samples: 4900,
                        sum: 295,
                        sum_squares: 295,
                        step_counts: [295],
                        p_value: 0.92,
                        significant: false,
                        confidence_interval: [-0.019, 0.021],
                    },
                ],
            },
            error_message: null,
        },
        {
            metric_uuid: 'c8d3e2f1-0000-4000-8000-000000000011',
            status: 'completed',
            result: {
                baseline: {
                    key: 'control',
                    number_of_samples: 5200,
                    sum: 14560,
                    sum_squares: 61152,
                },
                variant_results: [
                    {
                        key: 'test-a',
                        method: 'frequentist',
                        number_of_samples: 5100,
                        sum: 15300,
                        sum_squares: 68850,
                        p_value: 0.041,
                        significant: true,
                        confidence_interval: [0.004, 0.196],
                    },
                    {
                        key: 'test-b',
                        method: 'frequentist',
                        number_of_samples: 4900,
                        sum: 13230,
                        sum_squares: 55566,
                        p_value: 0.38,
                        significant: false,
                        confidence_interval: [-0.083, 0.117],
                    },
                ],
            },
            error_message: null,
        },
    ],
    _posthogUrl: 'https://us.posthog.com/project/1/experiments/2',
}

export const bayesianFallbackResults: ExperimentResultsData = {
    id: 'timeseries-fallback',
    experiment_id: 1,
    status: 'completed',
    total_metrics: 1,
    completed_metrics: 1,
    failed_metrics: 0,
    created_at: '2025-11-14T06:00:00Z',
    completed_at: '2025-11-14T06:00:00Z',
    query_to: '2025-11-13T23:59:00Z',
    result_source: 'timeseries_fallback',
    active_run: null,
    results: [
        {
            metric_uuid: 'd9e4f3a2-0000-4000-8000-000000000012',
            status: 'completed',
            result: {
                baseline: {
                    key: 'control',
                    number_of_samples: 840,
                    sum: 63,
                    sum_squares: 63,
                    step_counts: [63],
                },
                variant_results: [
                    {
                        key: 'test',
                        method: 'bayesian',
                        number_of_samples: 812,
                        sum: 74,
                        sum_squares: 74,
                        step_counts: [74],
                        chance_to_win: 0.86,
                        significant: false,
                        credible_interval: [-0.006, 0.038],
                    },
                ],
            },
            error_message: null,
        },
    ],
    _posthogUrl: 'https://us.posthog.com/project/1/experiments/1',
}

export const resultsGetResults: ExperimentResultsData = {
    experiment: { id: 2, name: 'Pricing page CTA' },
    metrics: {
        primary: {
            results: [
                {
                    index: 0,
                    metric: { uuid: 'e1f5a4b3-0000-4000-8000-000000000020', name: 'Checkout started' },
                    data: {
                        baseline: {
                            key: 'control',
                            number_of_samples: 5200,
                            sum: 312,
                            sum_squares: 312,
                            step_counts: [312],
                        },
                        variant_results: [
                            {
                                key: 'test-a',
                                method: 'bayesian',
                                number_of_samples: 5100,
                                sum: 410,
                                sum_squares: 410,
                                step_counts: [410],
                                chance_to_win: 0.997,
                                significant: true,
                                credible_interval: [0.011, 0.049],
                            },
                            {
                                key: 'test-b',
                                method: 'bayesian',
                                number_of_samples: 4900,
                                sum: 295,
                                sum_squares: 295,
                                step_counts: [295],
                                chance_to_win: 0.46,
                                significant: false,
                                credible_interval: [-0.019, 0.021],
                            },
                        ],
                    },
                },
                {
                    index: 1,
                    metric: { uuid: 'f2a6b5c4-0000-4000-8000-000000000021', name: 'Plan upgraded' },
                    data: null,
                },
            ],
        },
        secondary: {
            results: [
                {
                    index: 0,
                    metric: { uuid: 'a3b7c6d5-0000-4000-8000-000000000022', name: null },
                    data: {
                        baseline: { key: 'control', number_of_samples: 5200, sum: 14560, sum_squares: 61152 },
                        variant_results: [
                            {
                                key: 'test-a',
                                method: 'bayesian',
                                number_of_samples: 5100,
                                sum: 15300,
                                sum_squares: 68850,
                                chance_to_win: 0.81,
                                significant: false,
                                credible_interval: [-0.012, 0.21],
                            },
                            {
                                key: 'test-b',
                                method: 'bayesian',
                                number_of_samples: 4900,
                                sum: 13230,
                                sum_squares: 55566,
                                chance_to_win: 0.22,
                                significant: false,
                                credible_interval: [-0.11, 0.09],
                            },
                        ],
                    },
                },
            ],
        },
    },
    _posthogUrl: 'https://us.posthog.com/project/1/experiments/2',
}

const LONG_NAME =
    'Checkout redesign with progressive disclosure of shipping options and a reordered payment step for returning customers on mobile web'
const LONG_DESCRIPTION =
    'We think returning customers abandon checkout because the shipping step asks for information we already have. ' +
    'This experiment hides the shipping form behind a summary card, moves the payment step before the review step, and ' +
    'shows a single call to action. We measure checkout completion as the primary metric, and average order value, ' +
    'refund requests and support contacts as guardrails. The test runs for four weeks or until each variant reaches ' +
    'twenty thousand exposures, whichever comes later. Rollout is limited to the mobile web surface for now.'

const baseFlag = (
    variants: { key: string; name?: string; rollout_percentage?: number }[]
): ExperimentData['feature_flag'] => ({
    id: 900,
    key: 'audit-flag',
    filters: { groups: [{ rollout_percentage: 100 }], multivariate: { variants } },
})

const manyVariants = [
    { key: 'control', name: 'Current checkout', rollout_percentage: 13 },
    { key: 'summary-card', name: 'Summary card for shipping', rollout_percentage: 13 },
    { key: 'payment-first', name: 'Payment before review', rollout_percentage: 13 },
    { key: 'single-cta', name: 'Single call to action', rollout_percentage: 13 },
    { key: 'summary-card-and-payment-first', name: 'Summary card plus payment first', rollout_percentage: 12 },
    { key: 'all-changes-combined-for-returning-customers', name: 'Every change together', rollout_percentage: 12 },
    { key: 'express-pay', name: 'Express pay button', rollout_percentage: 12 },
    { key: 'guest-default', name: 'Guest checkout default', rollout_percentage: 12 },
]

const manyMetrics = Array.from({ length: 5 }, (_, i) => ({ kind: 'ExperimentMetric', event: `checkout_step_${i}` }))

export const longContentExperiment: ExperimentData = {
    id: 11,
    name: LONG_NAME,
    type: 'product',
    description: LONG_DESCRIPTION,
    feature_flag_key: 'checkout-redesign-progressive-disclosure-shipping-options-reordered-payment-mobile-web',
    status: 'running',
    start_date: '2026-10-01T10:00:00Z',
    created_at: '2026-09-28T09:00:00Z',
    feature_flag: baseFlag(manyVariants),
    metrics: manyMetrics,
    metrics_secondary: manyMetrics,
}

export const noVariantsExperiment: ExperimentData = {
    id: 12,
    name: 'Search ranking tweak',
    type: 'product',
    feature_flag_key: 'search-ranking-tweak',
    status: 'running',
    start_date: '2026-10-05T10:00:00Z',
    created_at: '2026-10-01T09:00:00Z',
    feature_flag: { id: 901, key: 'search-ranking-tweak', filters: { groups: [], multivariate: null } },
}

export const controlOnlyExperiment: ExperimentData = {
    ...noVariantsExperiment,
    id: 13,
    name: 'Control only draft',
    status: 'draft',
    start_date: null,
    feature_flag: baseFlag([{ key: 'control', rollout_percentage: 100 }]),
}

export const minimalExperiment: ExperimentData = { id: 14, name: 'Bare experiment' }

export const nullishExperiment: ExperimentData = {
    id: 15,
    name: '',
    type: undefined,
    description: null,
    feature_flag_key: undefined,
    start_date: null,
    end_date: null,
    feature_flag: null,
}

export const stoppedEarlyExperiment: ExperimentData = {
    id: 16,
    name: 'Annual plan nudge',
    type: 'web',
    feature_flag_key: 'annual-plan-nudge',
    status: 'stopped',
    start_date: '2026-08-01T10:00:00Z',
    end_date: '2026-08-09T10:00:00Z',
    created_at: '2026-07-28T09:00:00Z',
    feature_flag: baseFlag([
        { key: 'control', rollout_percentage: 50 },
        { key: 'test', rollout_percentage: 50 },
    ]),
    conclusion: 'stopped_early',
    conclusion_comment: 'Stopped after a pricing change shipped to every user mid-test.',
}

export const lostExperiment: ExperimentData = {
    ...stoppedEarlyExperiment,
    id: 17,
    name: 'Lost result',
    conclusion: 'lost',
}

export const inconclusiveExperiment: ExperimentData = {
    ...stoppedEarlyExperiment,
    id: 18,
    name: 'Inconclusive result',
    conclusion: 'inconclusive',
    conclusion_comment: null,
}

export const completeNoConclusionExperiment: ExperimentData = {
    ...stoppedEarlyExperiment,
    id: 19,
    name: 'Ended without a conclusion',
    conclusion: null,
    conclusion_comment: null,
}

export const archivedExperiment: ExperimentData = {
    ...stoppedEarlyExperiment,
    id: 20,
    name: 'Archived one',
    archived: true,
}

export const pausedExperiment: ExperimentData = {
    ...runningExperiment,
    id: 21,
    name: 'Paused one',
    status: 'paused',
}

export const exposureFrozenExperiment: ExperimentData = {
    ...runningExperiment,
    id: 22,
    name: 'Exposure frozen one',
    status: 'exposure_frozen',
}

/** Tool outputs without `status` fall back to the dates, which say this one ended. */
export const noStatusExperiment: ExperimentData = {
    ...stoppedEarlyExperiment,
    id: 23,
    name: 'No status field',
    status: undefined,
}

const listRowStatuses: Partial<ExperimentData>[] = [
    { status: 'draft', start_date: null },
    { status: 'running', start_date: '2026-10-01T10:00:00Z' },
    { status: 'stopped', start_date: '2026-08-01T10:00:00Z', end_date: '2026-09-01T10:00:00Z', conclusion: 'won' },
    { status: 'stopped', start_date: '2026-07-01T10:00:00Z', end_date: '2026-07-20T10:00:00Z', archived: true },
]

const longListRows: ExperimentData[] = Array.from({ length: 30 }, (_, i) => ({
    id: 100 + i,
    name: i % 7 === 0 ? `${LONG_NAME} ${i}` : `Audit experiment ${String(i + 1).padStart(2, '0')}`,
    feature_flag_key: i % 5 === 0 ? `audit-flag-with-a-rather-long-key-number-${i}` : `audit-flag-${i}`,
    created_at: '2026-06-01T09:00:00Z',
    feature_flag: baseFlag(
        i % 6 === 0
            ? manyVariants
            : [
                  { key: 'control', rollout_percentage: 50 },
                  { key: 'test', rollout_percentage: 50 },
              ]
    ),
    ...listRowStatuses[i % listRowStatuses.length],
}))

export const longList: ExperimentListData = { count: 140, results: longListRows }

export const emptyList: ExperimentListData = { count: 0, results: [] }

/** Only runs on a click, so the delay never reaches a snapshot. */
export const loadFakeExperimentDetail = async (experiment: ExperimentData): Promise<ExperimentData | null> => {
    await new Promise((resolve) => setTimeout(resolve, 300))
    return { ...longContentExperiment, id: experiment.id, name: experiment.name }
}

const meanResult = (variantKeys: string[]): ExperimentMetricResult => ({
    baseline: { key: 'control', number_of_samples: 12034, sum: 498211, sum_squares: 30_000_000 },
    variant_results: variantKeys.map((key, i) => ({
        key,
        method: 'bayesian' as const,
        number_of_samples: 11900 + i * 37,
        sum: 498211 * (1 + (i - 2) * 0.03),
        sum_squares: 30_000_000,
        chance_to_win: [0.12, 0.5, 0.97, 0.999, 0.03, 0.66, 0.81][i % 7],
        significant: i === 3,
        credible_interval: [-0.02, 0.05],
    })),
})

const funnelFrequentist = (pValue: number | null): ExperimentMetricResult => ({
    baseline: { key: 'control', number_of_samples: 5000, sum: 400, step_counts: [400] },
    variant_results: [
        {
            key: 'test',
            method: 'frequentist',
            number_of_samples: 5000,
            sum: 380,
            step_counts: [380],
            p_value: pValue,
            significant: pValue != null ? pValue < 0.05 : null,
            confidence_interval: [-0.03, 0.01],
        },
    ],
})

const missingStats: ExperimentMetricResult = {
    baseline: { key: 'control', number_of_samples: 0, sum: 0 },
    variant_results: [
        { key: 'test', number_of_samples: 0, sum: 0 },
        { key: 'test-2', number_of_samples: 120, sum: 30, method: 'bayesian', chance_to_win: null, significant: null },
    ],
}

const percentileResult: ExperimentMetricResult = {
    baseline: { key: 'control', number_of_samples: 3000, sum: 2700, quantile_grid: [1830, 1700, 1950] },
    variant_results: [
        {
            key: 'test',
            method: 'bayesian',
            number_of_samples: 2950,
            sum: 2650,
            quantile_grid: [1620, 1500, 1740],
            chance_to_win: 0.04,
            significant: true,
        },
    ],
}

const metricRow = (
    index: number,
    name: string | null,
    data: ExperimentMetricResult | null,
    goal: string | null = 'increase'
): ExperimentMetricResultRow => ({
    index,
    metric: { uuid: `00000000-0000-4000-8000-0000000000${String(index).padStart(2, '0')}`, name, goal },
    data,
})

export const manyMetricsResults: ExperimentResultsData = {
    experiment: { id: 11, name: LONG_NAME },
    metrics: {
        primary: {
            results: [
                metricRow(
                    0,
                    'Checkout completed within the same session after viewing the redesigned shipping summary card',
                    meanResult(manyVariants.slice(1).map((variant) => variant.key))
                ),
                metricRow(1, 'Checkout completion rate', funnelFrequentist(0.0004)),
                metricRow(2, 'Time to first paint on the payment step (p90)', percentileResult, 'decrease'),
                metricRow(3, 'Refund requests', null),
                metricRow(4, 'Support contacts', funnelFrequentist(null)),
            ],
        },
        secondary: {
            results: [
                metricRow(0, 'Average order value', meanResult(['test-1', 'test-2'])),
                metricRow(1, 'Items per order', meanResult(['test-1', 'test-2'])),
                metricRow(2, null, meanResult(['test-1', 'test-2'])),
                metricRow(3, 'Newsletter sign ups', funnelFrequentist(0.2)),
                metricRow(4, 'Saved card usage', missingStats),
            ],
        },
    },
}

export const missingStatsResults: ExperimentResultsData = {
    experiment: { id: 12, name: 'Search ranking tweak' },
    metrics: { primary: { results: [metricRow(0, 'Search to click', missingStats)] } },
}
