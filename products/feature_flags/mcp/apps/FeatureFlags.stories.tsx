import type { Meta, StoryObj } from '@storybook/react'

import { McpThemeDecorator } from '@posthog/mcp-ui/storybook/decorator'

import {
    type FeatureFlagData,
    type FeatureFlagListData,
    FeatureFlagListView,
    type FeatureFlagTestingData,
    FeatureFlagTestingView,
    FeatureFlagView,
} from './index'

const meta: Meta = {
    title: 'MCP Apps/Feature Flags',
    decorators: [McpThemeDecorator],
    parameters: {
        testOptions: {
            // McpThemeDecorator doesn't have dark mode built-in by default so just disable this to avoid duplicated snapshots
            skipDarkMode: true,
        },
    },
}
export default meta

type Story = StoryObj<{}>

const sampleBooleanFlag: FeatureFlagData = {
    id: 1,
    key: 'enable-new-dashboard',
    name: 'New dashboard experience',
    description: 'Enables the redesigned dashboard for selected users.',
    active: true,
    filters: {
        groups: [
            {
                properties: [{ key: 'email', value: '@posthog.com', operator: 'icontains', type: 'person' }],
                rollout_percentage: 100,
            },
            {
                properties: [],
                rollout_percentage: 50,
            },
        ],
    },
    tags: ['frontend', 'experiment'],
    updated_at: '2025-12-15T14:30:00Z',
    last_called_at: '2025-12-16T08:00:00Z',
    _posthogUrl: 'https://us.posthog.com/project/1/feature_flags/1',
}

const sampleMultivariateFlag: FeatureFlagData = {
    id: 2,
    key: 'checkout-flow-variant',
    name: 'Checkout flow experiment',
    description: 'A/B/C test for the checkout experience.',
    active: true,
    filters: {
        groups: [
            {
                properties: [{ key: 'plan', value: 'enterprise', operator: 'exact', type: 'person' }],
                rollout_percentage: 100,
                variant: 'test-a',
            },
            {
                properties: [],
                rollout_percentage: 80,
            },
        ],
        multivariate: {
            variants: [
                { key: 'control', name: 'Current flow', rollout_percentage: 50 },
                { key: 'test-a', name: 'Streamlined', rollout_percentage: 30 },
                { key: 'test-b', name: 'One-page', rollout_percentage: 20 },
            ],
        },
    },
    tags: ['checkout', 'growth'],
    updated_at: '2025-12-20T09:00:00Z',
    _posthogUrl: 'https://us.posthog.com/project/1/feature_flags/2',
}

const sampleInactiveFlag: FeatureFlagData = {
    id: 3,
    key: 'deprecated-feature',
    name: 'Old feature toggle',
    active: false,
    filters: {
        groups: [
            {
                properties: [],
                rollout_percentage: 0,
            },
        ],
    },
    updated_at: '2024-06-01T00:00:00Z',
}

export const BooleanFlag: Story = {
    render: () => <FeatureFlagView flag={sampleBooleanFlag} />,
    name: 'Boolean flag',
}

export const MultivariateFlag: Story = {
    render: () => <FeatureFlagView flag={sampleMultivariateFlag} />,
    name: 'Multivariate flag with variant override',
}

export const InactiveFlag: Story = {
    render: () => <FeatureFlagView flag={sampleInactiveFlag} />,
    name: 'Inactive flag',
}

const sampleNewFlag: FeatureFlagData = {
    id: 4,
    key: 'new-checkout',
    name: 'New checkout flow',
    active: false,
    evaluation_runtime: 'all',
    last_called_at: null,
    filters: {
        groups: [
            {
                properties: [{ key: 'email', value: '@example.com', operator: 'icontains', type: 'person' }],
                rollout_percentage: 10,
            },
        ],
    },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleNullRolloutFlag: FeatureFlagData = {
    id: 5,
    key: 'beta-search',
    name: 'Beta search',
    active: true,
    filters: { groups: [{ properties: [], rollout_percentage: null }] },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleConditionWithoutPropertiesFlag: FeatureFlagData = {
    id: 6,
    key: 'pricing-page-v2',
    name: 'Pricing page v2',
    active: true,
    filters: {
        groups: [
            {
                properties: [{ key: 'country', value: 'GB', operator: 'exact', type: 'person' }],
                rollout_percentage: 50,
            },
            { rollout_percentage: 20 },
        ],
    },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleRulesFlag: FeatureFlagData = {
    id: 7,
    key: 'onboarding-tour',
    name: 'Onboarding tour',
    active: true,
    filters: { version: 2 },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleRemoteConfigFlag: FeatureFlagData = {
    id: 8,
    key: 'app-theme',
    name: 'App theme colors',
    active: true,
    is_remote_configuration: true,
    evaluation_runtime: 'client',
    filters: {
        groups: [{ properties: [], rollout_percentage: 100 }],
        payloads: { true: '{"backgroundColor": "#1d4aff", "accentColor": "#f54e00"}' },
    },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleRemoteConfigOffFlag: FeatureFlagData = {
    ...sampleRemoteConfigFlag,
    id: 9,
    key: 'checkout-banner',
    name: 'Checkout banner text',
    active: false,
    filters: {
        groups: [{ properties: [], rollout_percentage: 100 }],
        payloads: { true: '{"bannerText": null}' },
    },
}

const sampleEncryptedRemoteConfigFlag: FeatureFlagData = {
    ...sampleRemoteConfigFlag,
    id: 10,
    key: 'model-settings',
    name: 'Model settings for the assistant',
    evaluation_runtime: 'server',
    has_encrypted_payloads: true,
    filters: {
        groups: [{ properties: [], rollout_percentage: 100 }],
        payloads: { true: 'encrypted' },
    },
}

const sampleGroupFlag: FeatureFlagData = {
    id: 11,
    key: 'usage-based-billing',
    name: 'Usage-based billing',
    active: true,
    evaluation_runtime: 'server',
    filters: {
        aggregation_group_type_index: 0,
        groups: [
            {
                properties: [{ key: 'plan', value: 'enterprise', operator: 'exact', type: 'group' }],
                rollout_percentage: 50,
            },
        ],
    },
    updated_at: '2026-12-01T05:00:00Z',
}

export const NewFlag: Story = {
    render: () => <FeatureFlagView flag={sampleNewFlag} />,
    name: 'New flag, as create returns it',
}

export const NullRollout: Story = {
    render: () => <FeatureFlagView flag={sampleNullRolloutFlag} />,
    name: 'Condition with no rollout set',
}

export const ConditionWithoutProperties: Story = {
    render: () => <FeatureFlagView flag={sampleConditionWithoutPropertiesFlag} />,
    name: 'Catch-all condition with no properties key',
}

export const RulesFlag: Story = {
    render: () => <FeatureFlagView flag={sampleRulesFlag} />,
    name: 'Flag that uses rules',
}

export const RemoteConfig: Story = {
    render: () => <FeatureFlagView flag={sampleRemoteConfigFlag} />,
    name: 'Remote config',
}

export const RemoteConfigOff: Story = {
    render: () => <FeatureFlagView flag={sampleRemoteConfigOffFlag} />,
    name: 'Remote config that is off',
}

export const EncryptedRemoteConfig: Story = {
    render: () => <FeatureFlagView flag={sampleEncryptedRemoteConfigFlag} />,
    name: 'Encrypted remote config',
}

export const GroupFlag: Story = {
    render: () => <FeatureFlagView flag={sampleGroupFlag} />,
    name: 'Flag that targets groups',
}

const sampleNoConditionsFlag: FeatureFlagData = {
    id: 12,
    key: 'dark-mode',
    name: 'Dark mode',
    active: true,
    filters: { groups: [] },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleBooleanPayloadFlag: FeatureFlagData = {
    id: 13,
    key: 'promo-banner',
    name: 'Promo banner',
    active: true,
    evaluation_runtime: 'client',
    filters: {
        groups: [{ properties: [], rollout_percentage: 25 }],
        payloads: { true: '{"text": "20% off this week", "link": "/pricing"}' },
    },
    updated_at: '2026-12-01T05:00:00Z',
    last_called_at: '2026-12-02T10:00:00Z',
}

const sampleExperimentFlag: FeatureFlagData = {
    id: 14,
    key: 'upload-button-test',
    name: 'Upload button test',
    active: true,
    filters: {
        groups: [{ properties: [], rollout_percentage: 100 }],
        multivariate: {
            variants: [
                { key: 'control', name: 'Current button', rollout_percentage: 50 },
                { key: 'test', name: 'New button', rollout_percentage: 50 },
            ],
        },
        payloads: { test: '{"label": "Upload files"}' },
    },
    experiment_set: [21],
    experiment_set_metadata: [{ id: 21, name: 'New upload button', is_running: true }],
    updated_at: '2026-12-01T05:00:00Z',
    last_called_at: '2026-12-02T10:00:00Z',
}

const sampleCohortFlag: FeatureFlagData = {
    id: 15,
    key: 'beta-sharing',
    name: 'Beta sharing',
    active: true,
    filters: {
        groups: [
            {
                properties: [
                    { key: 'id', type: 'cohort', value: 5, operator: 'in', cohort_name: 'Beta testers' },
                    { key: 'email', type: 'person', value: '@hedgebox.net', operator: 'ends_with' },
                ],
                rollout_percentage: 100,
            },
        ],
    },
    updated_at: '2026-12-01T05:00:00Z',
}

const sampleRemoteConfigNoValueFlag: FeatureFlagData = {
    ...sampleRemoteConfigFlag,
    id: 16,
    key: 'support-hours',
    name: 'Support hours text',
    filters: { groups: [{ properties: [], rollout_percentage: 100 }], payloads: {} },
}

export const NoConditions: Story = {
    render: () => <FeatureFlagView flag={sampleNoConditionsFlag} />,
    name: 'Flag with no release conditions',
}

export const BooleanPayload: Story = {
    render: () => <FeatureFlagView flag={sampleBooleanPayloadFlag} />,
    name: 'Boolean flag with a payload',
}

export const ExperimentFlag: Story = {
    render: () => <FeatureFlagView flag={sampleExperimentFlag} />,
    name: 'Flag that belongs to an experiment, with variant payloads',
}

export const CohortCondition: Story = {
    render: () => <FeatureFlagView flag={sampleCohortFlag} />,
    name: 'Condition on a cohort',
}

export const RemoteConfigNoValue: Story = {
    render: () => <FeatureFlagView flag={sampleRemoteConfigNoValueFlag} />,
    name: 'Remote config with no value',
}

export const KeyNotFound: Story = {
    render: () => <FeatureFlagView flag={{ found: false, key: 'new-checkout' } as FeatureFlagData} />,
    name: 'Lookup by key that finds no flag',
}

const sampleListData: FeatureFlagListData = {
    count: 5,
    next: null,
    previous: null,
    results: [
        sampleBooleanFlag,
        sampleMultivariateFlag,
        sampleInactiveFlag,
        sampleNullRolloutFlag,
        sampleRemoteConfigFlag,
    ],
    _posthogUrl: 'https://us.posthog.com/project/1/feature_flags',
}

export const FlagList: Story = {
    render: () => <FeatureFlagListView data={sampleListData} />,
    name: 'Flag list',
}

const sampleTestingMatchedData: FeatureFlagTestingData = {
    flag_key: 'enable-new-dashboard',
    result: true,
    reason: 'condition_match',
    condition_index: 0,
    payload: { variant: 'control', config: { layout: 'grid' } },
    person_properties: {
        email: 'user@posthog.com',
        plan: 'enterprise',
    },
    conditions: [
        {
            index: 0,
            matched: true,
            rollout_percentage: 100,
            properties: [{ key: 'email', value: '@posthog.com', operator: 'icontains', type: 'person' }],
            explanation: 'All properties matched and rollout passed',
        },
        {
            index: 1,
            matched: false,
            rollout_percentage: 50,
            properties: [],
            explanation: 'Earlier condition already matched',
        },
    ],
}

const sampleTestingNoMatchData: FeatureFlagTestingData = {
    flag_key: 'checkout-flow-variant',
    result: false,
    reason: 'no_condition_match',
    condition_index: null,
    payload: null,
    person_properties: {
        email: 'user@example.com',
        plan: 'free',
    },
    conditions: [
        {
            index: 0,
            matched: false,
            rollout_percentage: 100,
            variant: 'test-a',
            properties: [{ key: 'plan', value: 'enterprise', operator: 'exact', type: 'person' }],
            explanation: 'Property "plan" did not match: expected "enterprise", got "free"',
        },
        {
            index: 1,
            matched: false,
            rollout_percentage: 80,
            properties: [],
            explanation: 'User excluded by rollout percentage',
        },
    ],
}

export const TestingMatched: Story = {
    render: () => <FeatureFlagTestingView flag={sampleTestingMatchedData} />,
    name: 'Testing view — matched',
}

export const TestingNoMatch: Story = {
    render: () => <FeatureFlagTestingView flag={sampleTestingNoMatchData} />,
    name: 'Testing view — no match',
}

const sampleTestingNotFoundData: FeatureFlagTestingData = {
    flag_key: 'new-checkout',
    result: false,
    reason: 'flag_not_found',
    condition_index: null,
    payload: null,
    person_properties: {},
    conditions: [],
}

export const TestingNotFound: Story = {
    render: () => <FeatureFlagTestingView flag={sampleTestingNotFoundData} />,
    name: 'Testing view, flag that is off or client only',
}
