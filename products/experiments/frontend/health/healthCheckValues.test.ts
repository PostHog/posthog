import { type ExperimentExposureQueryResponse, NodeKind } from '~/queries/schema/schema-general'

import {
    type HealthCheckRule,
    type HealthCheckValues,
    type HealthReading,
    healthCheckReadings,
    healthCheckShowsDecidingValue,
    healthExposureSplit,
    healthRuleReadings,
} from './healthCheckValues'

const SRM_RULE: HealthCheckRule = {
    value: 'p_value',
    threshold: 0.001,
    warns: 'below',
    test: 'chi_squared',
    minimum: { value: 'compared_count', threshold: 100 },
}

const MULTIPLE_RULE: HealthCheckRule = {
    value: 'multiple_variant_percentage',
    threshold: 5,
    warns: 'above',
    test: null,
    minimum: { value: 'multiple_variant_count', threshold: 5 },
}

const exposures = (
    totalExposures: Record<string, number>,
    expected?: Record<string, number>
): ExperimentExposureQueryResponse => ({
    kind: NodeKind.ExperimentExposureQuery,
    timeseries: [],
    total_exposures: totalExposures,
    date_range: { date_from: '2026-10-19T00:00:00Z' },
    sample_ratio_mismatch: expected ? { expected, p_value: 0.71 } : undefined,
})

describe('healthCheckValues', () => {
    it.each<{ name: string; values: HealthCheckValues; expected: HealthReading[] }>([
        {
            name: 'the sample ratio check leaves its p-value to the rule',
            values: { p_value: 0.71, compared_count: 9199, multiple_variant_count: 403 },
            expected: [
                { label: 'Users compared', text: '9,199' },
                { label: 'In more than one variant', text: '403' },
            ],
        },
        {
            name: 'the share in more than one variant goes with its count',
            values: {
                exposed_count: 9602,
                multiple_variant_count: 403,
                multiple_variant_percentage: 4.197,
                multiple_variant_handling: 'exclude',
            },
            expected: [
                { label: 'Exposed users', text: '9,602' },
                { label: 'In more than one variant', text: '403 · 4.2%' },
                { label: 'Multiple variant handling', text: 'Exclude from analysis' },
            ],
        },
        {
            name: "the new users in variants the flag doesn't serve go with their share",
            values: { unserved_exposed_count: 2960, unserved_exposed_percentage: 100 },
            expected: [{ label: "New users in variants the flag doesn't serve", text: '2,960 · 100%' }],
        },
        {
            name: 'a metric count reads as n of m',
            values: { metric_count: 3, completed_metric_count: 2, failed_metric_count: 1, calculated_at: null },
            expected: [
                { label: 'Metrics calculated', text: '2 of 3' },
                { label: 'Metrics whose calculation failed', text: '1' },
            ],
        },
        {
            name: "a compile count reads as n of m, and names the metrics it couldn't check",
            values: { metric_count: 4, invalid_metric_count: 1, unchecked_metric_count: 2 },
            expected: [
                { label: "Metrics whose query doesn't compile", text: '1 of 4' },
                { label: "Metrics it couldn't check", text: '2' },
            ],
        },
        {
            name: 'an exposure event without a record reads as unknown',
            values: { event: 'purchase', event_received: null },
            expected: [
                { label: 'Exposure event', text: 'purchase' },
                { label: 'Received by this project', text: 'Unknown' },
            ],
        },
        {
            name: 'a deleted flag reads as deleted, whatever else it serves',
            values: { flag_active: true, flag_deleted: true, flag_rolled_out: true, shipped_variant: 'test' },
            expected: [{ label: 'Feature flag', text: 'Deleted' }],
        },
        {
            name: 'a shipped variant names the variant',
            values: { flag_active: true, flag_deleted: false, flag_rolled_out: true, shipped_variant: 'test' },
            expected: [{ label: 'Feature flag', text: 'On, serves only "test"' }],
        },
        {
            name: 'a rule that is gone reads as no experiment rule next to the rule at launch',
            values: {
                flag_key_at_launch: 'checkout',
                flag_key: 'checkout',
                rule_split_at_launch: 'control 50% / test 50%',
                rule_split: null,
                rule_rollout_at_launch_percentage: 80,
                rule_holdout_at_launch_percentage: null,
            },
            expected: [
                { label: 'Feature flag key at launch', text: 'checkout' },
                { label: 'Feature flag key', text: 'checkout' },
                { label: 'Rule variants at launch', text: 'control 50% / test 50%' },
                { label: 'Rule variants', text: 'No experiment rule' },
                { label: 'Rule rollout at launch', text: '80%' },
                { label: 'Rule holdout at launch', text: 'No holdout' },
            ],
        },
        {
            name: 'a rule without its history shows only the rule now',
            values: {
                flag_key: 'checkout',
                rule_split: 'control 50% / test 50%',
                rule_rollout_percentage: 20,
                rule_holdout_percentage: 10,
            },
            expected: [
                { label: 'Feature flag key', text: 'checkout' },
                { label: 'Rule variants', text: 'control 50% / test 50%' },
                { label: 'Rule rollout', text: '20%' },
                { label: 'Rule holdout', text: '10%' },
            ],
        },
        {
            name: 'a setting that is off still shows',
            values: { only_count_matured_users: false },
            expected: [{ label: 'Require completed conversion or retention window', text: 'Off' }],
        },
        {
            name: 'the primary metric count shows on its own line without the metrics that wait',
            values: { primary_metric_count: 1, secondary_metric_count: 0 },
            expected: [
                { label: 'Primary metrics', text: '1' },
                { label: 'Secondary metrics', text: '0' },
            ],
        },
        {
            name: 'the secondary metric count goes with the significant ones, after the confidence level',
            values: {
                secondary_metric_count: 6,
                significant_secondary_metric_count: 3,
                stats_method: 'bayesian',
                confidence_level_percentage: 95,
            },
            expected: [
                { label: 'Confidence level', text: '95%, Bayesian' },
                { label: 'Significant secondary metrics', text: '3 of 6' },
            ],
        },
        {
            name: 'the primary metric count goes with the metrics that wait',
            values: { only_count_matured_users: true, primary_metric_count: 2, waiting_metric_count: 1 },
            expected: [
                { label: 'Require completed conversion or retention window', text: 'On' },
                { label: "Primary metrics that can't count users yet", text: '1 of 2' },
            ],
        },
        {
            name: 'the sample so far reads against the planned sample',
            values: { metric_name: 'Checkout completed', sample_count: 9602, planned_sample_count: 14800 },
            expected: [
                { label: 'Metric', text: 'Checkout completed' },
                { label: 'Users so far', text: '9,602 of 14,800 planned' },
            ],
        },
        {
            name: 'the start of a significant run reads as a date after the sample',
            values: { sample_count: 9602, significant_since_at: '2026-11-14T20:00:00+00:00' },
            expected: [
                { label: 'Users so far', text: '9,602' },
                { label: 'Significant since', time: '2026-11-14T20:00:00+00:00', asDate: true },
            ],
        },
        {
            name: 'a billing limit that is not reached still shows',
            values: { events_billing_limit_reached: false },
            expected: [{ label: 'Product analytics billing limit', text: 'Not reached' }],
        },
        {
            name: 'a reached billing limit shows when it lifts as a date',
            values: {
                feature_flags_billing_limit_reached: true,
                feature_flags_billing_limit_ends_at: '2026-12-01T00:00:00+00:00',
            },
            expected: [
                { label: 'Feature flags billing limit', text: 'Reached' },
                { label: 'Limited until', time: '2026-12-01T00:00:00+00:00', asDate: true },
            ],
        },
    ])('healthCheckReadings: $name', ({ values, expected }) => {
        expect(healthCheckReadings(values, 'users')).toEqual(expected)
    })

    it.each([
        { name: 'before its end the daily calculation still runs', now: '2026-11-12T12:00:00Z', label: 'runs until' },
        { name: 'after its end the daily calculation has stopped', now: '2026-12-19T12:00:00Z', label: 'stopped on' },
    ])('healthCheckReadings: $name', ({ now, label }) => {
        jest.useFakeTimers().setSystemTime(new Date(now))
        try {
            expect(
                healthCheckReadings(
                    { since_start_hours: 552, daily_calculation_ends_at: '2026-12-18T09:00:00+00:00' },
                    'users'
                )
            ).toEqual([
                { label: 'Running for', text: '23 days' },
                { label: `Daily calculation ${label}`, time: '2026-12-18T09:00:00+00:00', asDate: true },
            ])
        } finally {
            jest.useRealTimers()
        }
    })

    it.each([
        {
            name: 'a passed test shows its result',
            status: 'passed' as const,
            expected: [
                { label: 'Test', text: 'Chi-squared, exposed users against the planned split' },
                { label: 'Result', text: 'p = 0.71' },
                { label: 'Warns when', text: 'p is below 0.001' },
                { label: 'Warns from', text: '100 users compared' },
            ],
        },
        {
            name: "a test that doesn't apply decided nothing, so it shows no result",
            status: 'not_applicable' as const,
            expected: [
                { label: 'Test', text: 'Chi-squared, exposed users against the planned split' },
                { label: 'Warns when', text: 'p is below 0.001' },
                { label: 'Warns from', text: '100 users compared' },
            ],
        },
    ])('healthRuleReadings: $name', ({ status, expected }) => {
        expect(healthRuleReadings({ status, values: { p_value: 0.71 } }, SRM_RULE, 'users')).toEqual(expected)
    })

    it('healthRuleReadings: the pre-exposure test reads like the sample ratio test', () => {
        const rule: HealthCheckRule = {
            value: 'pre_exposure_p_value',
            threshold: 0.001,
            warns: 'below',
            test: 'welch',
            minimum: null,
        }

        expect(
            healthRuleReadings({ status: 'finding', values: { pre_exposure_p_value: 0.00002 } }, rule, 'users')
        ).toEqual([
            { label: 'Test', text: "Welch's test, each variant's mean before exposure against the control's" },
            { label: 'Result', text: 'p = 0.00002' },
            { label: 'Warns when', text: 'p is below 0.001' },
        ])
    })

    it('healthRuleReadings: no exposure at all reads as none', () => {
        const rule: HealthCheckRule = {
            value: 'exposed_count',
            threshold: 1,
            warns: 'below',
            test: null,
            minimum: { value: 'since_launch_hours', threshold: 24 },
        }

        expect(healthRuleReadings({ status: 'passed', values: {} }, rule, 'groups')).toEqual([
            { label: 'Warns when', text: 'No groups are exposed' },
            { label: 'Warns from', text: '24 hours after launch' },
        ])
    })

    it('healthRuleReadings: the running time reads in days', () => {
        const rule: HealthCheckRule = {
            value: 'since_start_hours',
            threshold: 1440,
            warns: 'above',
            test: null,
            minimum: null,
        }

        expect(healthRuleReadings({ status: 'passed', values: {} }, rule, 'users')).toEqual([
            { label: 'Warns when', text: 'The experiment runs for more than 60 days' },
        ])
    })

    it('healthRuleReadings: the unserved check names the users it counts', () => {
        const rule: HealthCheckRule = {
            value: 'unserved_exposed_percentage',
            threshold: 1,
            warns: 'above',
            test: null,
            minimum: { value: 'unserved_exposed_count', threshold: 5 },
        }

        expect(healthRuleReadings({ status: 'passed', values: {} }, rule, 'users')).toEqual([
            {
                label: 'Warns when',
                text: "More than 1% of the users first exposed after the flag's last save are in variants that it doesn't serve",
            },
            { label: 'Warns from', text: "5 users in variants that the flag doesn't serve" },
        ])
    })

    it.each<{ name: string; values: HealthCheckValues; expected: boolean }>([
        {
            name: 'a share from enough users',
            values: { multiple_variant_percentage: 60, multiple_variant_count: 30 },
            expected: true,
        },
        {
            name: 'a share from too few users',
            values: { multiple_variant_percentage: 60, multiple_variant_count: 3 },
            expected: false,
        },
        { name: 'no share', values: { multiple_variant_count: 30 }, expected: false },
    ])('healthCheckShowsDecidingValue: $name', ({ values, expected }) => {
        expect(healthCheckShowsDecidingValue({ values, rule: MULTIPLE_RULE })).toBe(expected)
    })

    it.each([
        {
            name: 'shares of the compared variants against the planned split',
            answer: exposures({ control: 600, test: 400, $multiple: 50 }, { control: 500, test: 500 }),
            expected: [
                { variant: 'control', exposedCount: 600, exposedPercentage: 60, plannedPercentage: 50 },
                { variant: 'test', exposedCount: 400, exposedPercentage: 40, plannedPercentage: 50 },
            ],
        },
        {
            name: 'no plan before the sample ratio test runs',
            answer: exposures({ control: 30, test: 10, $multiple: 2 }),
            expected: [
                { variant: 'control', exposedCount: 30, exposedPercentage: 75, plannedPercentage: null },
                { variant: 'test', exposedCount: 10, exposedPercentage: 25, plannedPercentage: null },
            ],
        },
        {
            name: 'the variants in the order of the experiment',
            answer: {
                ...exposures({ test: 10, control: 30 }),
                timeseries: [
                    { variant: 'control', days: [], exposure_counts: [] },
                    { variant: 'test', days: [], exposure_counts: [] },
                ],
            },
            expected: [
                { variant: 'control', exposedCount: 30, exposedPercentage: 75, plannedPercentage: null },
                { variant: 'test', exposedCount: 10, exposedPercentage: 25, plannedPercentage: null },
            ],
        },
        { name: 'nothing without exposures', answer: exposures({ control: 0, test: 0 }), expected: null },
    ])('healthExposureSplit: $name', ({ answer, expected }) => {
        expect(healthExposureSplit(answer)).toEqual(expected)
    })
})
