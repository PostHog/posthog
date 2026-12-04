import { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'
import EXPERIMENT_WITH_MEAN_METRIC from '~/mocks/fixtures/api/experiments/experiment_with_mean_metric.json'
import { NodeKind } from '~/queries/schema/schema-general'

import { userEvent } from 'storybook/test'

import { recalculationMocks } from './recalculationMocks'

const NOW = '2026-12-01T12:00:00Z'
const START = '2026-11-27T10:00:00Z'
const DAYS = ['2026-11-27', '2026-11-28', '2026-11-29', '2026-11-30', '2026-12-01']
const VARIANTS = ['control', 'test-1', 'test-2']
const FLAG = EXPERIMENT_WITH_MEAN_METRIC.feature_flag.key

const zeroExposures = (finding: Record<string, unknown>, flagLastCalledAt: string): Record<string, unknown> => ({
    kind: 'ExperimentExposureQuery',
    is_cached: false,
    last_refresh: NOW,
    date_range: { date_from: START, date_to: NOW, explicitDate: true },
    timeseries: VARIANTS.map((variant) => ({ variant, days: DAYS, exposure_counts: DAYS.map(() => 0) })),
    total_exposures: Object.fromEntries(VARIANTS.map((variant) => [variant, 0])),
    sample_ratio_mismatch: null,
    health_findings: [{ code: 'zero_exposures', check: 'zero_exposures', diagnostic_ref: null, ...finding }],
    health_checks: [
        {
            key: 'zero_exposures',
            name: 'Exposures not received since launch',
            status: 'finding',
            reason: null,
            values: { exposed_count: 0, since_launch_hours: 98, flag_last_called_at: flagLastCalledAt },
            as_of: NOW,
        },
    ],
})

const FLAG_NOT_CALLED = zeroExposures(
    {
        subcode: 'flag_not_called',
        reason: null,
        severity: 'warning',
        title: 'No users exposed: the feature flag has no recorded calls',
        detail: `PostHog hasn't recorded a call of the feature flag "${FLAG}" during the experiment, so nobody is counted as exposed.`,
        evidence: { hours_since_launch: 98 },
        actions: ['show_setup_code'],
    },
    '2026-11-24T08:00:00Z'
)

const TEST_ACCOUNTS_ONLY = zeroExposures(
    {
        subcode: 'calls_not_counted',
        reason: 'test_account_filter',
        severity: 'warning',
        title: 'No users exposed: the test account filter removes all of them',
        detail: `The exposure criteria filter out test accounts, and the project's test account filters match all 12 users that got a variant of the feature flag "${FLAG}" during the experiment, so nobody is counted as exposed.`,
        evidence: { hours_since_launch: 98, exposed_without_test_account_filter: 12 },
        actions: ['edit_exposure_criteria', 'open_feature_flag'],
    },
    '2026-12-01T10:00:00Z'
)

const RECALCULATION = recalculationMocks(EXPERIMENT_WITH_MEAN_METRIC, () => null)

const mocks = (exposures: Record<string, unknown>): ReturnType<typeof mswDecorator> =>
    mswDecorator({
        get: {
            ...RECALCULATION.get,
            [`/api/projects/:team_id/experiments/${EXPERIMENT_WITH_MEAN_METRIC.id}/`]: {
                ...EXPERIMENT_WITH_MEAN_METRIC,
                start_date: START,
                status: 'running',
            },
            [`/api/projects/:team_id/experiments/${EXPERIMENT_WITH_MEAN_METRIC.id}/health/`]: {
                findings: [],
                checks: [],
            },
            [`/api/projects/:team_id/experiment_holdouts`]: [],
            [`/api/projects/:team_id/experiment_saved_metrics/`]: [],
            [`/api/projects/:team_id/feature_flags/${EXPERIMENT_WITH_MEAN_METRIC.feature_flag.id}/`]: {},
            [`/api/projects/:team_id/feature_flags/${EXPERIMENT_WITH_MEAN_METRIC.feature_flag.id}/status/`]: {},
            [`/api/environments/:team_id/default_release_conditions/`]: [],
        },
        post: {
            ...RECALCULATION.post,
            '/api/environments/:team_id/query/:kind': async ({ request }) => {
                const body = (await request.json()) as Record<string, any>
                return body.query.kind === NodeKind.ExperimentExposureQuery ? [200, exposures] : [404]
            },
        },
    })

const meta: Meta = {
    component: App,
    title: 'Scenes-App/Experiments/Zero exposure cause',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: NOW,
        pageUrl: urls.experiment(EXPERIMENT_WITH_MEAN_METRIC.id),
        featureFlags: [FEATURE_FLAGS.EXPERIMENT_HEALTH_FINDINGS],
        testOptions: { snapshotBrowsers: [] },
    },
}
export default meta

type Story = StoryObj<{}>

export const FlagNotCalled: Story = {
    decorators: [mocks(FLAG_NOT_CALLED)],
    play: async ({ canvasElement }) => {
        await within(canvasElement).findByText('Flag not called', {}, { timeout: 15000 })
    },
}

export const TestAccountsOnlyOpen: Story = {
    decorators: [mocks(TEST_ACCOUNTS_ONLY)],
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await canvas.findByText('Test account filter removes everyone', {}, { timeout: 15000 })
        await userEvent.click(canvas.getByText('Exposures'))
        await canvas.findByText('12 got a variant, all test accounts')
    },
}
