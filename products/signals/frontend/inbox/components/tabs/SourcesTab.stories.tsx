import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import type { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'
import userEvent from '@testing-library/user-event'
import { useActions } from 'kea'
import { useEffect } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { teamLogic } from 'scenes/teamLogic'

import { useStorybookMocks } from '~/mocks/browser'

import { availableSourcesLogic } from 'products/data_warehouse/frontend/scenes/NewSourceScene/availableSourcesLogic'
import type {
    AlertPatternPreviewResponseApi,
    SourceFilterCatalogApi,
} from 'products/signals/frontend/generated/api.schemas'

import { ERROR_TRACKING_SIGNAL_SOURCE_TYPES } from '../../signalSourcesLogic'
import { SignalSourceConfig, SignalSourceProduct, SignalSourceType } from '../../types'
import { SourcesTab } from './SourcesTab'

// Every axis the sources tab renders from: which sources are armed
// (SignalSourceConfig rows), which PostHog products are on (team opt-ins), and which usage
// events exist (event definitions). Each control drives one of the three mocks.
interface PanelState {
    // Armed sources
    errorTrackingArmed: boolean
    /** Replay Vision arms per scanner, so this stands in for "the first scanner emits signals". */
    replayVisionArmed: boolean
    sessionReplayArmed: boolean
    supportArmed: boolean
    aiObservabilityArmed: boolean
    productAnalyticsArmed: boolean
    healthChecksArmed: boolean
    // Product enablement (team opt-ins)
    exceptionAutocaptureOn: boolean
    sessionRecordingOn: boolean
    conversationsOn: boolean
    // Usage (event definitions present)
    hasExceptionEvents: boolean
    hasAiEvents: boolean
    hasAnalyticsEvents: boolean
    eventDefinitionsUnavailable: boolean
    sourceConfigsUnavailable: boolean
    externalConnections: boolean
    linearConnected: boolean
    // Team config (signals/config)
    anomalyScoringAvailable: boolean
    anomalyScoringEnabled: boolean
}

function sourceConfig(
    sourceProduct: SignalSourceProduct,
    sourceType: SignalSourceType,
    enabled: boolean
): SignalSourceConfig {
    return {
        id: `${sourceProduct}_${sourceType}`,
        source_product: sourceProduct,
        source_type: sourceType,
        enabled,
        config: {},
        created_at: '2024-03-20T00:00:00Z',
        updated_at: '2024-03-20T00:00:00Z',
        status: null,
    }
}

function sourceConfigsFor(state: PanelState): SignalSourceConfig[] {
    return [
        ...(state.externalConnections
            ? [
                  sourceConfig(SignalSourceProduct.Github, SignalSourceType.Issue, true),
                  {
                      ...sourceConfig(SignalSourceProduct.Jira, SignalSourceType.Issue, false),
                      config: { steering: 'Prioritize issues affecting sign-in and checkout.' },
                  },
                  {
                      ...sourceConfig(SignalSourceProduct.Sentry, SignalSourceType.Issue, true),
                      status: 'failed' as SignalSourceConfig['status'],
                  },
              ]
            : []),
        ...(state.linearConnected
            ? [
                  {
                      ...sourceConfig(SignalSourceProduct.Linear, SignalSourceType.Issue, true),
                      config: { hogql_filter: { expression: 'assignee_id IS NULL', catalog_version: 1 } },
                  },
              ]
            : []),
        ...ERROR_TRACKING_SIGNAL_SOURCE_TYPES.map((sourceType) =>
            sourceConfig(SignalSourceProduct.ErrorTracking, sourceType, state.errorTrackingArmed)
        ),
        sourceConfig(
            SignalSourceProduct.SessionReplay,
            SignalSourceType.SessionAnalysisCluster,
            state.sessionReplayArmed
        ),
        sourceConfig(SignalSourceProduct.Conversations, SignalSourceType.Ticket, state.supportArmed),
        sourceConfig(SignalSourceProduct.LlmAnalytics, SignalSourceType.EvaluationReport, state.aiObservabilityArmed),
        {
            ...sourceConfig(
                SignalSourceProduct.Analytics,
                SignalSourceType.AnomalyInvestigation,
                state.productAnalyticsArmed
            ),
            config: { alert_allow_patterns: ['(?i)revenue|signup'], alert_block_patterns: ['(?i)test'] },
        },
        sourceConfig(SignalSourceProduct.HealthChecks, SignalSourceType.HealthIssue, state.healthChecksArmed),
    ]
}

function connectedWarehouseSources(state: PanelState): string[] {
    return [
        ...(state.externalConnections ? ['Github', 'Jira', 'Sentry'] : []),
        ...(state.linearConnected ? ['Linear'] : []),
    ]
}

const LINEAR_FILTER_CATALOG: SourceFilterCatalogApi = {
    source_product: 'linear',
    source_type: 'issue',
    catalog_version: 1,
    filter_fields: [
        {
            name: 'assignee_id',
            type: 'string',
            description: 'ID of the user assigned to the issue. Null when the issue is unassigned.',
        },
    ],
    starter_expressions: ['assignee_id IS NULL'],
    preview_supported: true,
}

/** Ten scanners, so the roster's per-scanner list renders on and off rows, the filter, and the cap. */
function scannersFor(state: PanelState): Record<string, unknown>[] {
    return [
        {
            id: 'scanner-checkout',
            name: 'Checkout confusion',
            description: 'Watches for hesitation and repeated attempts on the checkout step.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: state.replayVisionArmed,
        },
        {
            id: 'scanner-onboarding',
            name: 'Onboarding drop-off',
            description: 'Sorts abandoned onboarding sessions into reasons.',
            scanner_type: 'classifier',
            enabled: true,
            emits_signals: false,
        },
        {
            id: 'scanner-pricing-rage',
            name: 'Rage clicks on pricing',
            description: 'Flags sessions with repeated rapid clicks on the pricing table.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: state.replayVisionArmed,
        },
        {
            id: 'scanner-search-dead-ends',
            name: 'Search dead ends',
            description: 'Finds searches that return nothing and are abandoned.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: false,
        },
        {
            id: 'scanner-frustration-score',
            name: 'Frustration score',
            description: 'Scores each session for signs of frustration from 0 to 10.',
            scanner_type: 'scorer',
            enabled: true,
            emits_signals: state.replayVisionArmed,
        },
        {
            id: 'scanner-session-summary',
            name: 'Session summary',
            description: 'Writes a short summary of what the user tried to do.',
            scanner_type: 'summarizer',
            enabled: true,
            emits_signals: false,
        },
        {
            id: 'scanner-settings-confusion',
            name: 'Settings confusion',
            description: 'Watches for back-and-forth between settings pages without saving.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: false,
        },
        {
            id: 'scanner-billing-errors',
            name: 'Billing page errors',
            description: 'Catches error toasts and failed submissions on billing pages.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: state.replayVisionArmed,
        },
        {
            id: 'scanner-signup-validation',
            name: 'Signup form errors',
            description: 'Watches for validation errors that block signup.',
            scanner_type: 'monitor',
            enabled: true,
            emits_signals: false,
        },
        {
            id: 'scanner-docs-search',
            name: 'Docs search intent',
            description: 'Groups in-product docs searches by what the user wanted.',
            scanner_type: 'classifier',
            enabled: true,
            emits_signals: false,
        },
    ]
}

function eventDefinitionsFor(state: PanelState): { name: string; last_seen_at: string }[] {
    const names = [
        ...(state.hasExceptionEvents ? ['$exception'] : []),
        ...(state.hasAiEvents ? ['$ai_generation', '$ai_trace'] : []),
        ...(state.hasAnalyticsEvents ? ['$pageview', '$autocapture'] : []),
    ]
    return names.map((name) => ({ name, last_seen_at: new Date().toISOString() }))
}

const ALERT_PATTERN_PREVIEW: AlertPatternPreviewResponseApi = {
    alert_allow_patterns_error: null,
    alert_block_patterns_error: null,
    has_more: false,
    alerts: [
        {
            id: 'alert-1',
            name: 'Daily revenue below target',
            insight_name: 'Revenue by plan',
            insight_short_id: 'rev123',
            outcome: 'passed',
        },
        {
            id: 'alert-2',
            name: 'Signups dropped',
            insight_name: 'Weekly signups',
            insight_short_id: 'sig123',
            outcome: 'passed',
        },
        {
            id: 'alert-3',
            name: 'Revenue test alert',
            insight_name: 'Revenue by plan',
            insight_short_id: 'rev123',
            outcome: 'blocked',
        },
        {
            id: 'alert-4',
            name: '',
            insight_name: 'Pageview count',
            insight_short_id: 'pv123',
            outcome: 'not_allowed',
        },
    ],
}

function PanelHarness(state: PanelState): JSX.Element {
    useStorybookMocks({
        post: {
            '/api/projects/:team_id/signals/source_configs/alert_pattern_preview/': () => [200, ALERT_PATTERN_PREVIEW],
        },
        get: {
            '/api/environments/:team_id/external_data_sources/wizard/': () => [
                200,
                {
                    GitLab: {
                        name: 'GitLab',
                        label: 'GitLab',
                        iconPath: '/static/services/gitlab.svg',
                        caption: null,
                        supportsColumnSelection: false,
                        versions: [],
                        defaultVersion: '',
                        deprecatedVersions: [],
                        fields: [
                            {
                                name: 'gitlab_host',
                                label: 'GitLab instance URL',
                                type: 'text',
                                required: true,
                                secret: false,
                            },
                            {
                                name: 'personal_access_token',
                                label: 'Personal access token',
                                type: 'password',
                                required: true,
                                secret: true,
                            },
                            { name: 'project', label: 'Project', type: 'text', required: true, secret: false },
                        ],
                    },
                },
            ],
            '/api/environments/:team_id/': () => [
                200,
                {
                    ...MOCK_DEFAULT_TEAM,
                    autocapture_exceptions_opt_in: state.exceptionAutocaptureOn,
                    session_recording_opt_in: state.sessionRecordingOn,
                    conversations_enabled: state.conversationsOn,
                },
            ],
            '/api/projects/:team_id/signals/config/': () => [
                200,
                {
                    anomaly_scoring_available: state.anomalyScoringAvailable,
                    anomaly_scoring_enabled: state.anomalyScoringEnabled,
                },
            ],
            '/api/projects/:team_id/signals/source_configs/filter_catalogs/': () => [
                200,
                { results: state.linearConnected ? [LINEAR_FILTER_CATALOG] : [] },
            ],
            '/api/projects/:team_id/signals/source_configs/': () =>
                state.sourceConfigsUnavailable
                    ? [500, { detail: 'A server error occurred.' }]
                    : [200, { results: sourceConfigsFor(state) }],
            '/api/projects/:team_id/vision/scanners/': () => {
                const results = scannersFor(state)
                return [200, { count: results.length, next: null, previous: null, results }]
            },
            '/api/projects/:team_id/event_definitions/': () =>
                state.eventDefinitionsUnavailable
                    ? [500, { detail: "Couldn't check recent data." }]
                    : [
                          200,
                          {
                              count: eventDefinitionsFor(state).length,
                              next: null,
                              previous: null,
                              results: eventDefinitionsFor(state),
                          },
                      ],
            '/api/environments/:team_id/external_data_sources/': () => [
                200,
                {
                    count: connectedWarehouseSources(state).length,
                    next: null,
                    previous: null,
                    results: connectedWarehouseSources(state).length
                        ? connectedWarehouseSources(state).map((source_type, index) => ({
                              id: `source-${index}`,
                              source_type,
                              status: 'Completed',
                              schemas: [
                                  {
                                      id: `schema-${index}`,
                                      name: 'issues',
                                      should_sync: true,
                                      sync_type: 'full_refresh',
                                  },
                              ],
                          }))
                        : [],
                },
            ],
        },
    })

    // The panel loads on mount and the team is cached app-wide, so a control change has to
    // both remount the panel (the `key`) and refetch the team against the updated mock.
    const stateKey = JSON.stringify(state)
    const { loadCurrentTeam } = teamLogic.actions
    const { load: loadAvailableSources } = useActions(availableSourcesLogic)
    useEffect(() => {
        loadCurrentTeam()
        loadAvailableSources()
    }, [stateKey, loadCurrentTeam, loadAvailableSources])

    return (
        <div className="w-full max-w-4xl bg-surface-primary">
            <SourcesTab key={stateKey} />
        </div>
    )
}

const meta: Meta<typeof PanelHarness> = {
    title: 'Scenes-App/Inbox/SourcesTab',
    component: PanelHarness,
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2024-03-20',
    },
    args: {
        errorTrackingArmed: true,
        replayVisionArmed: true,
        sessionReplayArmed: true,
        supportArmed: false,
        aiObservabilityArmed: false,
        productAnalyticsArmed: false,
        healthChecksArmed: true,
        exceptionAutocaptureOn: true,
        sessionRecordingOn: true,
        conversationsOn: false,
        hasExceptionEvents: true,
        hasAiEvents: false,
        hasAnalyticsEvents: true,
        eventDefinitionsUnavailable: false,
        sourceConfigsUnavailable: false,
        externalConnections: false,
        linearConnected: false,
        anomalyScoringAvailable: true,
        anomalyScoringEnabled: true,
    },
}
export default meta

type Story = StoryObj<typeof PanelHarness>

/** Flip any control: armed sources, product opt-ins, and which usage events exist. */
export const Playground: Story = {}

/** Sources armed while every product is off: each PostHog card warns and offers "Turn it on". */
export const ArmedButProductsOff: Story = {
    args: {
        errorTrackingArmed: true,
        replayVisionArmed: true,
        sessionReplayArmed: true,
        supportArmed: true,
        exceptionAutocaptureOn: false,
        sessionRecordingOn: false,
        conversationsOn: false,
        hasExceptionEvents: false,
        hasAiEvents: false,
        hasAnalyticsEvents: false,
    },
}

/** Nothing armed and every product off: switches are disabled with the turn-on-the-product reason. */
export const ArmingBlocked: Story = {
    args: {
        errorTrackingArmed: false,
        replayVisionArmed: false,
        sessionReplayArmed: false,
        supportArmed: false,
        aiObservabilityArmed: false,
        productAnalyticsArmed: false,
        healthChecksArmed: false,
        exceptionAutocaptureOn: false,
        sessionRecordingOn: false,
        conversationsOn: false,
        hasExceptionEvents: false,
        hasAiEvents: false,
        hasAnalyticsEvents: false,
    },
}

/** Every product on and every source armed, with data flowing everywhere it can be measured. */
export const EverythingHealthy: Story = {
    args: {
        errorTrackingArmed: true,
        replayVisionArmed: true,
        sessionReplayArmed: true,
        supportArmed: true,
        aiObservabilityArmed: true,
        productAnalyticsArmed: true,
        healthChecksArmed: true,
        exceptionAutocaptureOn: true,
        sessionRecordingOn: true,
        conversationsOn: true,
        hasExceptionEvents: true,
        hasAiEvents: true,
        hasAnalyticsEvents: true,
    },
}

/** Products on but no recent events show the setup link. */
export const ProductsOnNoRecentData: Story = {
    args: {
        errorTrackingArmed: true,
        replayVisionArmed: true,
        sessionReplayArmed: true,
        supportArmed: true,
        aiObservabilityArmed: true,
        productAnalyticsArmed: true,
        exceptionAutocaptureOn: true,
        sessionRecordingOn: true,
        conversationsOn: true,
        hasExceptionEvents: false,
        hasAiEvents: false,
        hasAnalyticsEvents: false,
    },
}

/** A failed event-definition check shows the retry action without marking products as off. */
export const EventDefinitionsUnavailable: Story = {
    args: {
        errorTrackingArmed: true,
        aiObservabilityArmed: true,
        productAnalyticsArmed: true,
        exceptionAutocaptureOn: false,
        eventDefinitionsUnavailable: true,
    },
}

/** Exceptions flow from a server SDK while the autocapture opt-in is off: still counts as on. */
export const ServerSideExceptionsOnly: Story = {
    args: {
        errorTrackingArmed: true,
        exceptionAutocaptureOn: false,
        hasExceptionEvents: true,
    },
}

/** The source configs endpoint failed: the roster warns that its switches may be stale, and offers a retry. */
export const SourceConfigsUnavailable: Story = {
    args: {
        sourceConfigsUnavailable: true,
    },
}

/** Replay vision opened: user-created scanners as sub-rows with a button that opens each scanner page, capped at eight, with a filter. */
export const ReplayVisionExpanded: Story = {
    play: async ({ canvasElement }) => {
        const [expandButton] = await within(canvasElement).findAllByLabelText('Expand Replay vision')
        await userEvent.click(expandButton)
    },
}

/** Error tracking opened: a fixed list of signal types, so no filter, no cap, and no New button. */
export const ErrorTrackingExpanded: Story = {
    play: async ({ canvasElement }) => {
        const [expandButton] = await within(canvasElement).findAllByLabelText('Expand Error tracking')
        await userEvent.click(expandButton)
    },
}

/**
 * Product analytics opened with the all-alerts flag on: the alert scope choice, the allow and block patterns with a
 * preview of the alerts they let through and drop, and the anomaly scoring switch.
 */
export const ProductAnalyticsAlertScope: Story = {
    args: { productAnalyticsArmed: true },
    parameters: {
        featureFlags: [FEATURE_FLAGS.SIGNALS_ANALYTICS_ALL_ALERTS],
        testOptions: { snapshotBrowsers: [] },
    },
    play: async ({ canvasElement }) => {
        const [expandButton] = await within(canvasElement).findAllByLabelText('Expand Product analytics')
        await userEvent.click(expandButton)
    },
}

/** Connected tools stay in the roster even when they are off. */
export const ExternalSourcesConnected: Story = {
    args: { externalConnections: true },
}

/** Linear opened with source filters on: the teams line, then the button that opens the filter editor. */
export const LinearSourceFilter: Story = {
    args: { linearConnected: true },
    parameters: {
        featureFlags: [FEATURE_FLAGS.SIGNALS_SOURCE_FILTERS],
        testOptions: { snapshotBrowsers: [] },
    },
    play: async ({ canvasElement }) => {
        const [expandButton] = await within(canvasElement).findAllByLabelText('Expand Linear')
        await userEvent.click(expandButton)
    },
}

export const SourceCatalogFiltered: Story = {
    args: { externalConnections: true },
    play: async ({ canvasElement }) => {
        await userEvent.type(await within(canvasElement).findByLabelText('Search sources'), 'GitLab')
    },
}

export const SourceConnectionForm: Story = {
    args: { externalConnections: true },
    play: async ({ canvasElement }) => {
        await userEvent.click(await within(canvasElement).findByLabelText('Connect GitLab'))
    },
}
