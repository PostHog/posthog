import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'
import { useActions } from 'kea'
import { useEffect, useState } from 'react'

import { FEATURE_FLAGS, STORYBOOK_FEATURE_FLAGS } from 'lib/constants'
import { teamLogic } from 'scenes/teamLogic'

import { mswDecorator } from '~/mocks/browser'
import { billingJson } from '~/mocks/fixtures/_billing'
import preflightJson from '~/mocks/fixtures/_preflight.json'

import { SettingSectionId } from '../types'
import { SETTINGS_STORY_TEST_OPTIONS, SettingsStoryApp } from './SettingsStoryApp'
import { withTodayRailNav } from './withTodayRailNav'

interface StoryProps {
    sectionId: SettingSectionId
}

type Story = StoryObj<StoryProps>
const meta: Meta<StoryProps> = {
    title: 'Scenes-App/Settings/Environment',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2023-05-25',
        featureFlags: STORYBOOK_FEATURE_FLAGS,
        testOptions: SETTINGS_STORY_TEST_OPTIONS,
    },
    decorators: [
        mswDecorator({
            get: {
                '/_preflight': {
                    ...preflightJson,
                    cloud: true,
                    realm: 'cloud',
                },
                '/api/organizations/:organization_id/billing/': { products: [] },
                '/api/projects/:id/integrations': { results: [] },
                '/api/projects/:id/heatmap_screenshot/settings/': {
                    allowed_hostnames: [],
                    has_secret: false,
                    cookie_delivery_enabled: true,
                },
                '/api/projects/:id/heatmap_capture/settings/': {
                    capture_mode: 'url_allowlist',
                    url_allowlist: ['https://example.com/pricing'],
                    enforcement_enabled: false,
                    can_capture_all_urls: true,
                    capture_url_limit: null,
                },
                '/api/projects/:id/heatmap_capture/pages/': { pages: [] },
                // The GitHub section fetches both on mount; unmocked, their error toasts land in the snapshot.
                '/api/projects/:id/integrations/github/available_installations/': {
                    installations: [],
                    personal_github_connected: false,
                },
                '/api/users/@me/integrations/github/install_requests/': { results: [], install_url: null },
                '/api/projects/:id/core_memory': { results: [] },
                '/api/projects/:id/data_warehouse/data_quality_gate/': { gate_materialization_on_checks: true },
                '/api/projects/:id/hog_functions': { results: [] },
                '/api/projects/:id/pipeline_destination_configs': { results: [] },
                '/api/organizations/:id/pipeline_destinations': { results: [] },
                '/api/environments/:id/batch_exports': { results: [] },
                '/api/environments/:id/default_evaluation_contexts/': {
                    default_evaluation_contexts: [],
                    available_contexts: [],
                    hidden_contexts: [],
                    enabled: false,
                },
            },
            patch: {
                '/api/projects/:id': async ({ request }) => {
                    // bounce the setting back as is
                    const newTeamSettings = { ...MOCK_DEFAULT_TEAM, ...((await request.json()) as object) }
                    return [200, newTeamSettings]
                },
            },
        }),
    ],
    render: ({ sectionId }: StoryProps) => <SettingsStoryApp sectionId={sectionId} />,
}
export default meta

// -- Environment --
export const SettingsEnvironmentDetails: Story = { args: { sectionId: 'environment-details' } }

export const SettingsEnvironmentDetailsQuill: Story = withTodayRailNav(SettingsEnvironmentDetails)

export const SettingsEnvironmentCustomization: Story = { args: { sectionId: 'environment-customization' } }

export const SettingsEnvironmentCustomizationQuill: Story = withTodayRailNav(SettingsEnvironmentCustomization)

export const SettingsEnvironmentAutocapture: Story = { args: { sectionId: 'environment-autocapture' } }

export const SettingsEnvironmentAutocaptureQuill: Story = withTodayRailNav(SettingsEnvironmentAutocapture)

export const SettingsEnvironmentHeatmaps: Story = { args: { sectionId: 'environment-heatmaps' } }

export const SettingsEnvironmentHeatmapsQuill: Story = withTodayRailNav(SettingsEnvironmentHeatmaps)

export const SettingsEnvironmentHeatmapsScreenshotCookie: Story = {
    args: { sectionId: 'environment-heatmaps' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/heatmap_screenshot/settings/': {
                    allowed_hostnames: ['example.com'],
                    has_secret: true,
                    cookie_delivery_enabled: true,
                },
            },
        }),
    ],
    render: ({ sectionId }: StoryProps) => {
        const { loadCurrentTeamSuccess } = useActions(teamLogic)
        const [teamOverridden, setTeamOverridden] = useState(false)
        useEffect(() => {
            loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, heatmaps_screenshot_secret: 'phh_example1234abcd' })
            setTeamOverridden(true)
        }, [loadCurrentTeamSuccess])
        return <>{teamOverridden && <SettingsStoryApp sectionId={sectionId} />}</>
    },
}

export const SettingsEnvironmentProductAnalytics: Story = { args: { sectionId: 'environment-product-analytics' } }

export const SettingsEnvironmentProductAnalyticsQuill: Story = withTodayRailNav(SettingsEnvironmentProductAnalytics)

export const SettingsEnvironmentRevenueAnalytics: Story = { args: { sectionId: 'environment-revenue-analytics' } }

export const SettingsEnvironmentRevenueAnalyticsQuill: Story = withTodayRailNav(SettingsEnvironmentRevenueAnalytics)

export const SettingsEnvironmentMarketingAnalytics: Story = {
    args: { sectionId: 'environment-marketing-analytics' },
    parameters: {
        featureFlags: [...STORYBOOK_FEATURE_FLAGS, 'advance-marketing-analytics-settings'],
        msw: {
            mocks: {
                get: {
                    '/api/projects/:id/marketing_analytics/target_cpa_accounts/': {
                        accounts: [
                            {
                                customer_id: '1234567890',
                                name: 'Acme Ads',
                                currency: 'USD',
                                conversion_unit: 'google:primary',
                                conversion_label: 'Google Ads primary conversions',
                            },
                            {
                                customer_id: '9876543210',
                                name: 'Acme Ads EU',
                                currency: 'EUR',
                                conversion_unit: 'google:primary',
                                conversion_label: 'Google Ads primary conversions',
                            },
                        ],
                    },
                    '/api/projects/:id/marketing_analytics/brand_name_suggestions/': {
                        suggestions: [
                            { name: 'Acme Cloud', origin: 'brand_campaign', search_spend_share: 0.42 },
                            { name: 'acme', origin: 'search_console', search_spend_share: 0.3 },
                        ],
                    },
                },
                post: { '/api/environments/:team_id/query/DatabaseSchemaQuery/': { tables: {}, joins: [] } },
            },
        },
    },
}

export const SettingsEnvironmentMarketingAnalyticsQuill: Story = {
    ...withTodayRailNav(SettingsEnvironmentMarketingAnalytics),
    render: ({ sectionId }: StoryProps) => {
        const { loadCurrentTeamSuccess } = useActions(teamLogic)
        const [teamOverridden, setTeamOverridden] = useState(false)
        useEffect(() => {
            loadCurrentTeamSuccess({
                ...MOCK_DEFAULT_TEAM,
                marketing_analytics_config: {
                    ...MOCK_DEFAULT_TEAM.marketing_analytics_config,
                    brand_names: ['Acme', 'Acme Labs'],
                    target_cpa_by_account: {
                        '1234567890': { value: 45, currency: 'USD', conversionUnit: 'google:primary' },
                        '9876543210': { value: 40, currency: 'EUR', conversionUnit: 'posthog:signups' },
                    },
                },
            })
            setTeamOverridden(true)
        }, [loadCurrentTeamSuccess])
        return <>{teamOverridden && <SettingsStoryApp sectionId={sectionId} />}</>
    },
}

export const SettingsEnvironmentWebAnalytics: Story = { args: { sectionId: 'environment-web-analytics' } }

export const SettingsEnvironmentWebAnalyticsQuill: Story = withTodayRailNav(SettingsEnvironmentWebAnalytics)

const EXPERIMENTS_CONFIG_MOCK = {
    experiment_recalculation_times: ['02:00:00'],
    default_experiment_confidence_level: null,
    default_experiment_stats_method: null,
    default_only_count_matured_users: false,
    default_cuped_enabled: false,
    default_cuped_lookback_days: null,
    default_minimum_detectable_effect: 5,
    default_sequential_testing_enabled: false,
    default_sequential_tuning_parameter: null,
    flag_cleanup_repository: null,
}

export const SettingsEnvironmentExperiments: Story = {
    args: { sectionId: 'environment-experiments' },
    parameters: {
        // STORYBOOK_FEATURE_FLAGS enables every flag, so the flag-off picker needs the exclusion
        featureFlags: STORYBOOK_FEATURE_FLAGS.filter(
            (f) => f !== FEATURE_FLAGS.EXPERIMENT_MULTIPLE_RECALCULATION_TIMES
        ),
    },
    decorators: [
        mswDecorator({
            get: { '/api/projects/:id/experiments_config/': EXPERIMENTS_CONFIG_MOCK },
        }),
    ],
}

export const SettingsEnvironmentExperimentsQuill: Story = withTodayRailNav(SettingsEnvironmentExperiments)

export const SettingsEnvironmentExperimentsMultipleRecalculationTimes: Story = {
    args: { sectionId: 'environment-experiments' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/experiments_config/': {
                    ...EXPERIMENTS_CONFIG_MOCK,
                    experiment_recalculation_times: ['02:00:00', '14:00:00'],
                },
            },
        }),
    ],
}

export const SettingsEnvironmentReplay: Story = { args: { sectionId: 'environment-replay' } }

export const SettingsEnvironmentReplayQuill: Story = withTodayRailNav(SettingsEnvironmentReplay)

export const SettingsEnvironmentSurveys: Story = { args: { sectionId: 'environment-surveys' } }

export const SettingsEnvironmentSurveysQuill: Story = withTodayRailNav(SettingsEnvironmentSurveys)

export const SettingsEnvironmentFeatureFlags: Story = { args: { sectionId: 'environment-feature-flags' } }

export const SettingsEnvironmentFeatureFlagsQuill: Story = withTodayRailNav(SettingsEnvironmentFeatureFlags)

export const SettingsEnvironmentErrorTracking: Story = {
    args: { sectionId: 'environment-error-tracking' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/error_tracking/settings/retrieve_settings/': {
                    project_rate_limit_value: null,
                    project_rate_limit_bucket_size_minutes: null,
                    per_issue_rate_limit_value: null,
                    per_issue_rate_limit_bucket_size_minutes: null,
                    ingestion_enabled: true,
                },
            },
        }),
    ],
}

export const SettingsEnvironmentErrorTrackingQuill: Story = withTodayRailNav(SettingsEnvironmentErrorTracking)

export const SettingsEnvironmentErrorTrackingConfiguration: Story = {
    args: { sectionId: 'environment-error-tracking-configuration' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/error_tracking/settings/retrieve_settings/': {
                    project_rate_limit_value: null,
                    project_rate_limit_bucket_size_minutes: null,
                    per_issue_rate_limit_value: null,
                    per_issue_rate_limit_bucket_size_minutes: null,
                    ingestion_enabled: true,
                },
            },
        }),
    ],
}

export const SettingsEnvironmentErrorTrackingConfigurationQuill: Story = withTodayRailNav(
    SettingsEnvironmentErrorTrackingConfiguration
)

export const SettingsEnvironmentCSPReporting: Story = { args: { sectionId: 'environment-csp-reporting' } }

export const SettingsEnvironmentCSPReportingQuill: Story = withTodayRailNav(SettingsEnvironmentCSPReporting)

export const SettingsEnvironmentDataQuality: Story = { args: { sectionId: 'environment-data-quality' } }

export const SettingsEnvironmentDataQualityQuill: Story = withTodayRailNav(SettingsEnvironmentDataQuality)

export const SettingsEnvironmentPrivacy: Story = { args: { sectionId: 'environment-privacy' } }

export const SettingsEnvironmentPrivacyQuill: Story = withTodayRailNav(SettingsEnvironmentPrivacy)

export const SettingsEnvironmentMax: Story = { args: { sectionId: 'environment-max' } }

export const SettingsEnvironmentMaxQuill: Story = withTodayRailNav(SettingsEnvironmentMax)

export const SettingsEnvironmentIntegrations: Story = { args: { sectionId: 'environment-integrations' } }

export const SettingsEnvironmentIntegrationsQuill: Story = withTodayRailNav(SettingsEnvironmentIntegrations)

export const SettingsEnvironmentAccessControl: Story = { args: { sectionId: 'environment-access-control' } }

export const SettingsEnvironmentAccessControlQuill: Story = withTodayRailNav(SettingsEnvironmentAccessControl)

export const SettingsEnvironmentActivityLogs: Story = {
    args: { sectionId: 'environment-activity-logs' },
    // The mock organization holds no product features, so this section renders its pay gate.
    // Billing must list the audit logs feature, otherwise the gate falls through to the settings.
    decorators: [mswDecorator({ get: { '/api/organizations/:organization_id/billing/': billingJson } })],
}

export const SettingsEnvironmentActivityLogsQuill: Story = withTodayRailNav(SettingsEnvironmentActivityLogs)

export const SettingsEnvironmentDangerZone: Story = { args: { sectionId: 'environment-danger-zone' } }

export const SettingsEnvironmentDangerZoneQuill: Story = withTodayRailNav(SettingsEnvironmentDangerZone)

const BUSINESS_KNOWLEDGE_LIBRARIES = [
    { id: 'library-learned', name: 'Learned', is_default: true, source_count: 9, repos: [] },
    { id: 'library-public', name: 'Public docs', is_default: false, source_count: 12, repos: [] },
]

export const SettingsEnvironmentBusinessKnowledge: Story = {
    args: { sectionId: 'environment-business-knowledge' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/business_knowledge/settings/': {
                    learn_from_support_enabled: false,
                    support_enabled: true,
                },
                '/api/projects/:id/business_knowledge/repositories/status/': {
                    connected: false,
                    integration_id: null,
                    integration_name: '',
                    repos: [],
                },
            },
        }),
    ],
}

export const SettingsEnvironmentBusinessKnowledgeQuill: Story = withTodayRailNav(SettingsEnvironmentBusinessKnowledge)

export const SettingsEnvironmentBusinessKnowledgeSupportOff: Story = {
    args: { sectionId: 'environment-business-knowledge' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/business_knowledge/settings/': {
                    learn_from_support_enabled: false,
                    support_enabled: false,
                },
                '/api/projects/:id/business_knowledge/repositories/status/': {
                    connected: false,
                    integration_id: null,
                    integration_name: '',
                    repos: [],
                },
            },
        }),
    ],
}

export const SettingsEnvironmentBusinessKnowledgeLearningOnSupportOff: Story = {
    args: { sectionId: 'environment-business-knowledge' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/business_knowledge/settings/': {
                    learn_from_support_enabled: true,
                    support_enabled: false,
                },
                '/api/projects/:id/business_knowledge/libraries/': BUSINESS_KNOWLEDGE_LIBRARIES,
                '/api/projects/:id/business_knowledge/repositories/status/': {
                    connected: false,
                    integration_id: null,
                    integration_name: '',
                    repos: [],
                },
            },
        }),
    ],
}

export const SettingsEnvironmentBusinessKnowledgeLearningFromPastTickets: Story = {
    args: { sectionId: 'environment-business-knowledge' },
    parameters: { testOptions: { snapshotBrowsers: [] } },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/business_knowledge/settings/': {
                    learn_from_support_enabled: true,
                    support_enabled: true,
                    learning_backfill: {
                        status: 'running',
                        started_at: '2023-05-24T22:00:00Z',
                        finished_at: null,
                        tickets_read: 42,
                        tickets_in_progress: 3,
                        knowledge_created: 7,
                    },
                },
                '/api/projects/:id/business_knowledge/libraries/': BUSINESS_KNOWLEDGE_LIBRARIES,
                '/api/projects/:id/business_knowledge/repositories/status/': {
                    connected: false,
                    integration_id: null,
                    integration_name: '',
                    repos: [],
                },
            },
        }),
    ],
}

const codexSubscriptionMocks = (codex: Record<string, unknown>): Record<string, Record<string, unknown>> => ({
    get: {
        '/api/users/@me/integrations/codex/': codex,
    },
})

export const SettingsEnvironmentAiSubscriptionsUnavailable: Story = {
    args: { sectionId: 'environment-ai-subscriptions' },
    parameters: {
        featureFlags: STORYBOOK_FEATURE_FLAGS.filter((flag) => flag !== FEATURE_FLAGS.PHAI_SANDBOX_MODE),
        testOptions: { snapshotBrowsers: [] },
    },
}

export const SettingsEnvironmentAiSubscriptionsCodexConnected: Story = {
    args: { sectionId: 'environment-ai-subscriptions' },
    parameters: {
        msw: {
            mocks: codexSubscriptionMocks({
                status: 'connected',
                plan_type: 'pro',
                email: 'jane@example.com',
                connected_at: '2023-05-20T10:00:00Z',
            }),
        },
    },
}

export const SettingsEnvironmentAiSubscriptionsCodexConnectedQuill: Story = withTodayRailNav(
    SettingsEnvironmentAiSubscriptionsCodexConnected
)

export const SettingsEnvironmentAiSubscriptionsCodexReauthRequired: Story = {
    args: { sectionId: 'environment-ai-subscriptions' },
    parameters: {
        msw: {
            mocks: codexSubscriptionMocks({
                status: 'reauth_required',
                plan_type: 'plus',
                email: 'jane@example.com',
                connected_at: '2023-05-20T10:00:00Z',
            }),
        },
    },
}

export const SettingsEnvironmentAiSubscriptionsCodexConnectModal: Story = {
    args: { sectionId: 'environment-ai-subscriptions' },
    parameters: {
        msw: {
            mocks: codexSubscriptionMocks({
                status: 'not_connected',
                plan_type: null,
                email: null,
                connected_at: null,
            }),
        },
    },
    play: async ({ canvasElement }) => {
        const canvas = within(canvasElement)
        await userEvent.click(await canvas.findByText('Connect Codex'))
    },
}

export const SettingsEnvironmentAgentInstructions: Story = {
    args: { sectionId: 'environment-task-agent-instructions' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/tasks/config/': {
                    ai_run_preferences: null,
                    agent_instructions: 'Use pnpm, not npm.\nOpen pull requests as drafts.',
                },
                '/api/projects/:id/tasks/@me/config/': {
                    ai_run_preferences: null,
                    resolved_ai_run_defaults: null,
                    agent_instructions: '',
                },
            },
        }),
    ],
}

export const SettingsEnvironmentAgentInstructionsQuill: Story = withTodayRailNav(SettingsEnvironmentAgentInstructions)

export const SettingsMcpAnalyticsCustomHarnesses: Story = {
    args: { sectionId: 'mcp-analytics' },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:id/mcp_analytics/custom_harnesses/': [
                    {
                        id: '0193f2a1-0000-7000-8000-000000000001',
                        name: 'Acme agent',
                        match_pattern: 'acme-agent',
                        icon: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAApUlEQVR42tWX3Q2AMAiEW+IaOpDOqwPpIPXVmGJpQX54VXrcV6K5lIwrYw/mtRRJoevImTSAtHBrENAUr2mApnhNC6yXELTdvymwCZy7AAGuOGcIHzsggX6UQkwCmNsRCvEItFz2UohFgOquh0IcAr13S30/BoHRrxylzz8B7u+21e+bANc95Zzpq3HZlAhgoUEjH/jZAU0KTy2g5Lc/o5l5ODWvGwdJQtrvVp3WAAAAAElFTkSuQmCC',
                        created_at: '2023-05-20T10:00:00Z',
                        updated_at: '2023-05-20T10:00:00Z',
                    },
                    {
                        id: '0193f2a1-0000-7000-8000-000000000002',
                        name: 'Support bot',
                        match_pattern: 'support-bot',
                        icon: '',
                        created_at: '2023-05-21T10:00:00Z',
                        updated_at: '2023-05-21T10:00:00Z',
                    },
                ],
            },
        }),
    ],
}

export const SettingsMcpAnalyticsCustomHarnessesQuill: Story = withTodayRailNav(SettingsMcpAnalyticsCustomHarnesses)
