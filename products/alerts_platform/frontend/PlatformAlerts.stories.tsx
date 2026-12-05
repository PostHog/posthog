import { Meta, StoryObj } from '@storybook/react'
import { within } from '@testing-library/dom'

import { FEATURE_FLAGS } from 'lib/constants'
import { App } from 'scenes/App'
import { urls } from 'scenes/urls'

import { mswDecorator } from '~/mocks/browser'

import { userEvent } from 'storybook/test'

import {
    AlertReceiverApi,
    AlertRouteApi,
    AlertRouteMatchApi,
    PlatformAlertConfigurationApi,
    PlatformAlertDestinationApi,
    PlatformAlertEventApi,
    PlatformAlertFacetsApi,
} from './generated/api.schemas'
import { routingUrl } from './routing/platformAlertRoutingFormat'

const CONFIGURATION: PlatformAlertConfigurationApi = {
    id: '0192a5b0-0000-7000-8000-000000000001',
    name: 'Checkout errors above 100',
    enabled: true,
    labels: {},
    annotations: {},
    created_by: null,
    last_checked_at: null,
    last_error_message: null,
    state_timeline: [],
    destination_types: ['slack', 'pagerduty'],
    managed_via: {},
    source_kind: 'logs',
    alert_kind: 'threshold',
    source_config: {
        filters: { serviceNames: ['checkout'], severityLevels: ['error'] },
        condition: { threshold_count: 100, threshold_operator: 'above', window_minutes: 5 },
    },
    check_interval_minutes: 1,
    recurrence_unit: null,
    anchor_time: null,
    evaluation_periods: 3,
    datapoints_to_alarm: 2,
    cooldown_minutes: 30,
    send_resolved: true,
    schedule_restriction: { blocked_windows: [{ start: '22:00', end: '07:00' }] },
    next_check_at: '2026-10-05T12:01:00Z',
    consecutive_failures: 0,
    legacy_configuration_id: '0192a5b0-0000-7000-8000-0000000000aa',
    grouping: { mode: 'single', keys: [], max_instances: 100, on_overflow: 'degrade_visible' },
    snooze_until: null,
    check_status: 'ok',
    overflowed_groups: 0,
    overflow_is_lower_bound: false,
    owner: 'source',
    created_at: '2026-09-20T09:00:00Z',
    updated_at: '2026-10-01T09:00:00Z',
    alerts: [
        {
            id: '0192a5b0-0000-7000-8000-000000000101',
            grouping_key: '',
            state: 'firing',
            firing_started_at: '2026-10-05T11:42:00Z',
            last_notified_at: '2026-10-05T11:42:05Z',
            snooze_until: null,
            labels: {},
        },
    ],
}

const DISABLED_CONFIGURATION: PlatformAlertConfigurationApi = {
    ...CONFIGURATION,
    id: '0192a5b0-0000-7000-8000-000000000002',
    name: 'Daily signup volume below 10',
    enabled: false,
    destination_types: [],
    source_kind: 'insight',
    source_config: {
        insight_id: 42,
        condition: {
            threshold: { type: 'absolute', bounds: { lower: 10 } },
            comparison: { type: 'absolute_value' },
        },
    },
    recurrence_unit: 'day',
    anchor_time: '09:00',
    schedule_restriction: null,
    next_check_at: null,
    legacy_configuration_id: null,
    owner: 'platform',
    alerts: [],
}

const DISABLED_LOGS_CONFIGURATION: PlatformAlertConfigurationApi = {
    ...DISABLED_CONFIGURATION,
    source_kind: 'logs',
    source_config: CONFIGURATION.source_config,
}

const GROUPED_CONFIGURATION: PlatformAlertConfigurationApi = {
    ...CONFIGURATION,
    id: '0192a5b0-0000-7000-8000-000000000003',
    name: 'Errors per service above 100',
    legacy_configuration_id: null,
    owner: 'platform',
    destination_types: ['slack', 'teams', 'pagerduty', 'email'],
    labels: { team: 'checkout', severity: 'page' },
    annotations: {
        runbook_url: 'https://example.com/runbooks/checkout-errors',
        summary: '{{ $labels.service_name }} logged {{ $value }} errors',
    },
    grouping: {
        mode: 'by_result_labels',
        keys: ['service_name', 'severity_text'],
        max_instances: 3,
        on_overflow: 'degrade_visible',
    },
    overflowed_groups: 3,
    overflow_is_lower_bound: true,
    alerts: [
        {
            id: '0192a5b0-0000-7000-8000-000000000301',
            grouping_key: '{"service_name":"checkout","severity_text":"error"}',
            state: 'firing',
            firing_started_at: '2026-10-05T11:42:00Z',
            last_notified_at: '2026-10-05T11:42:05Z',
            snooze_until: null,
            labels: { service_name: 'checkout', severity_text: 'error' },
        },
        {
            id: '0192a5b0-0000-7000-8000-000000000302',
            grouping_key: '{"service_name":"payments-api","severity_text":"error"}',
            state: 'snoozed',
            firing_started_at: '2026-10-05T10:15:00Z',
            last_notified_at: '2026-10-05T10:15:04Z',
            snooze_until: '2026-10-06T10:00:00Z',
            labels: { service_name: 'payments-api', severity_text: 'error' },
        },
        {
            id: '0192a5b0-0000-7000-8000-000000000303',
            grouping_key: 'sha256:5f0c3e5b9a8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d9c8b7a6f5e4d3c2b',
            state: 'not_firing',
            firing_started_at: null,
            last_notified_at: null,
            snooze_until: null,
            labels: {
                service_name: 'recommendations-worker-with-a-very-long-service-name-from-kubernetes',
                severity_text: 'warn',
            },
        },
    ],
}

const SOURCE_KIND_OVERRIDES: Partial<PlatformAlertConfigurationApi>[] = [
    { name: 'Stripe sync failing', source_kind: 'warehouse_source', check_interval_minutes: 120 },
    { name: 'S3 export failing', source_kind: 'warehouse_destination', recurrence_unit: 'week' },
    {
        name: 'p95 latency above 500 ms',
        source_kind: 'metrics',
        recurrence_unit: 'month',
        snooze_until: '2026-10-07T09:00:00Z',
    },
    { name: 'Checkout spans erroring', source_kind: 'traces', check_interval_minutes: 15 },
    {
        name: 'New issues in checkout',
        source_kind: 'error_tracking',
        check_interval_minutes: 60,
        destination_types: [],
    },
]

const SOURCE_KIND_CONFIGURATIONS: PlatformAlertConfigurationApi[] = SOURCE_KIND_OVERRIDES.map((overrides, index) => ({
    ...CONFIGURATION,
    id: `0192a5b0-0000-7000-8000-00000000060${index + 1}`,
    source_config: {},
    legacy_configuration_id: null,
    alerts: [],
    ...overrides,
}))

const FILLER_CONFIGURATIONS: PlatformAlertConfigurationApi[] = Array.from({ length: 47 }, (_, index) => ({
    ...CONFIGURATION,
    id: `0192a5b0-0000-7000-8000-${String(700 + index).padStart(12, '0')}`,
    name: `Service ${index + 1} errors above 100`,
    legacy_configuration_id: null,
    alerts: [],
}))

const ROUTED_CONFIGURATION: PlatformAlertConfigurationApi = {
    ...CONFIGURATION,
    id: '0192a5b0-0000-7000-8000-000000000004',
    owner: 'platform',
    labels: { team: 'infra', severity: 'critical' },
    annotations: { runbook: 'https://example.com/runbooks/api-errors' },
}

const RECEIVERS: AlertReceiverApi[] = [
    {
        id: '0192a5b0-0000-7000-8000-000000000401',
        name: 'Infra incidents',
        type: 'webhook',
        enabled: true,
        route_count: 2,
        webhook_url: 'https://hooks.example.com',
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000402',
        name: 'Checkout team',
        type: 'teams',
        enabled: false,
        route_count: 1,
        webhook_url: 'https://example.webhook.office.com',
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000403',
        name: 'Infra on-call',
        type: 'pagerduty',
        enabled: true,
        route_count: 0,
        pagerduty_routing_key: '••••c3d4',
        pagerduty_severity: 'critical',
        pagerduty_region: 'us',
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000404',
        name: 'Platform incidents',
        type: 'incident_io',
        enabled: true,
        route_count: 0,
        incident_io_alert_source_config_id: '01GW2G3V0S59R238FAHPDS1R66',
        incident_io_secret: '••••a9f2',
    },
]

const ROUTES: AlertRouteApi[] = [
    {
        id: '0192a5b0-0000-7000-8000-000000000501',
        receiver_id: RECEIVERS[0].id,
        matchers: [
            { label: 'team', value: 'infra' },
            { label: 'severity', value: 'critical' },
        ],
        event_kinds: ['firing', 'resolved', 'errored', 'broken'],
        enabled: true,
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000502',
        receiver_id: RECEIVERS[0].id,
        matchers: [],
        event_kinds: ['firing', 'resolved'],
        enabled: false,
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000503',
        receiver_id: RECEIVERS[1].id,
        matchers: [{ label: 'team', value: 'checkout' }],
        event_kinds: ['firing', 'resolved', 'errored', 'broken'],
        enabled: true,
    },
]

const FACETS: PlatformAlertFacetsApi = {
    source_kinds: [
        { value: 'logs', count: 3 },
        { value: 'metrics', count: 1 },
    ],
    statuses: [
        { value: 'firing', count: 2 },
        { value: 'not_firing', count: 1 },
        { value: 'disabled', count: 1 },
    ],
}

function drawerGroup(
    index: number,
    service: string,
    firingSince: string | null
): PlatformAlertConfigurationApi['alerts'][number] {
    return {
        id: `0192a5b0-0000-7000-8000-00000000090${index}`,
        grouping_key: `{"service_name":"${service}"}`,
        state: firingSince ? 'firing' : 'not_firing',
        firing_started_at: firingSince,
        last_notified_at: firingSince,
        snooze_until: null,
        labels: { service_name: service },
    }
}

const DRAWER_CONFIGURATION: PlatformAlertConfigurationApi = {
    ...CONFIGURATION,
    id: '0192a5b0-0000-7000-8000-000000000009',
    name: 'Checkout errors above 10 in 5 min',
    // Logs keeps its destinations outside the platform, so the Notifications tab needs a kind that does not.
    source_kind: 'metrics',
    owner: 'platform',
    legacy_configuration_id: null,
    check_interval_minutes: 5,
    labels: { team: 'infra', severity: 'critical' },
    annotations: {
        summary: 'Checkout errors are above normal.',
        runbook_url: 'https://example.com/runbooks/checkout',
    },
    last_checked_at: '2026-10-05T11:55:00Z',
    state_timeline: [
        { start: '2026-10-04T12:00:00Z', end: '2026-10-04T15:00:00Z', state: 'not_firing', enabled: true },
        { start: '2026-10-04T15:00:00Z', end: '2026-10-04T15:30:00Z', state: 'firing', enabled: true },
        { start: '2026-10-04T15:30:00Z', end: '2026-10-05T11:42:00Z', state: 'not_firing', enabled: true },
        { start: '2026-10-05T11:42:00Z', end: '2026-10-05T12:00:00Z', state: 'firing', enabled: true },
    ],
    grouping: { mode: 'by_result_labels', keys: ['service_name'], max_instances: 100, on_overflow: 'degrade_visible' },
    alerts: [
        drawerGroup(1, 'checkout', '2026-10-05T11:42:00Z'),
        drawerGroup(2, 'cart', '2026-10-05T11:50:00Z'),
        drawerGroup(3, 'payments-api', null),
        drawerGroup(4, 'search', null),
    ],
}

const DRAWER_DESTINATIONS: PlatformAlertDestinationApi[] = [
    {
        id: '0192a5b0-0000-7000-8000-000000000911',
        type: 'webhook',
        enabled: true,
        event_kinds: ['firing', 'resolved'],
        webhook_url: 'https://hooks.example.com/checkout',
    },
    {
        id: '0192a5b0-0000-7000-8000-000000000912',
        type: 'pagerduty',
        enabled: true,
        event_kinds: ['firing', 'resolved', 'errored', 'broken'],
        pagerduty_routing_key: '••••b7e1',
        pagerduty_severity: 'critical',
        pagerduty_region: 'us',
    },
]

function drawerEvent(
    occurredAt: string,
    group: PlatformAlertConfigurationApi['alerts'][number],
    previousState: PlatformAlertEventApi['state'],
    state: PlatformAlertEventApi['state'],
    value: number
): PlatformAlertEventApi {
    return {
        occurred_at: occurredAt,
        kind: 'check',
        previous_state: previousState,
        state,
        value,
        error_message: null,
        grouping_key: group.grouping_key,
        condition: {},
    }
}

const [CHECKOUT_GROUP, CART_GROUP] = DRAWER_CONFIGURATION.alerts
const DRAWER_EVENTS: PlatformAlertEventApi[] = [
    drawerEvent('2026-10-05T11:50:00Z', CART_GROUP, 'not_firing', 'firing', 14),
    drawerEvent('2026-10-05T11:42:00Z', CHECKOUT_GROUP, 'not_firing', 'firing', 23),
    drawerEvent('2026-10-04T15:30:00Z', CHECKOUT_GROUP, 'firing', 'not_firing', 3),
    drawerEvent('2026-10-04T15:00:00Z', CHECKOUT_GROUP, 'not_firing', 'firing', 12),
]

const meta: Meta = {
    component: App,
    title: 'Scenes-App/PlatformAlerts',
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2026-10-05T12:00:00Z',
        featureFlags: [FEATURE_FLAGS.PLATFORM_ALERTS],
    },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/platform_alerts/': {
                    count: 3 + SOURCE_KIND_CONFIGURATIONS.length,
                    next: null,
                    previous: null,
                    results: [
                        CONFIGURATION,
                        DISABLED_CONFIGURATION,
                        GROUPED_CONFIGURATION,
                        ...SOURCE_KIND_CONFIGURATIONS,
                    ],
                },
                '/api/projects/:team_id/platform_alerts/facets/': FACETS,
                [`/api/projects/:team_id/platform_alerts/${CONFIGURATION.id}/`]: CONFIGURATION,
                [`/api/projects/:team_id/platform_alerts/${DISABLED_CONFIGURATION.id}/`]: DISABLED_CONFIGURATION,
                [`/api/projects/:team_id/platform_alerts/${GROUPED_CONFIGURATION.id}/`]: GROUPED_CONFIGURATION,
                [`/api/projects/:team_id/platform_alerts/${ROUTED_CONFIGURATION.id}/`]: ROUTED_CONFIGURATION,
                [`/api/projects/:team_id/platform_alerts/${DRAWER_CONFIGURATION.id}/`]: DRAWER_CONFIGURATION,
                [`/api/projects/:team_id/platform_alerts/${DRAWER_CONFIGURATION.id}/events/`]: DRAWER_EVENTS,
                [`/api/projects/:team_id/platform_alerts/${DRAWER_CONFIGURATION.id}/destinations/`]:
                    DRAWER_DESTINATIONS,
                '/api/projects/:team_id/platform_alert_receivers/': RECEIVERS,
                '/api/projects/:team_id/platform_alert_routes/': ROUTES,
            },
            post: {
                [`/api/projects/:team_id/platform_alerts/${GROUPED_CONFIGURATION.id}/snooze_group/`]:
                    GROUPED_CONFIGURATION.alerts[0],
                '/api/projects/:team_id/platform_alert_routes/matching/': [
                    { route: ROUTES[0], receiver: RECEIVERS[0] },
                ] satisfies AlertRouteMatchApi[],
            },
        }),
    ],
}
export default meta

type Story = StoryObj<{}>

export const List: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
}

export const ListIntervalTooltipOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(DISABLED_CONFIGURATION.name)
        const interval = within(name.closest('tr') as HTMLElement).getByText('1d')
        await userEvent.hover(interval)
        await within(document.body).findByText('Every day at 09:00')
    },
}

export const ListTypeTooltipOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText('S3 export failing')
        const type = within(name.closest('tr') as HTMLElement).getByRole('img', { name: 'Warehouse destination' })
        await userEvent.hover(type)
        await within(document.body).findByText('Warehouse destination')
    },
}

export const ListDestinationTooltipOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(CONFIGURATION.name)
        const destination = within(name.closest('tr') as HTMLElement).getByRole('img', { name: 'PagerDuty' })
        await userEvent.hover(destination)
        await within(document.body).findByText('PagerDuty')
    },
}

export const ListMuteTooltipOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(GROUPED_CONFIGURATION.name)
        const marker = within(name.closest('tr') as HTMLElement).getByRole('img', { name: /^1\sgroup snoozed$/ })
        await userEvent.hover(marker)
        await within(document.body).findByText('1 group snoozed. Their notifications are on hold.')
    },
}

export const ListGroupsExpanded: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    // A native click rather than userEvent, for the reason in DetailGroupedSnoozeMenuOpen.
    play: async ({ canvasElement }) => {
        await within(canvasElement).findByText('Errors per service above 100')
        canvasElement.querySelector<HTMLElement>('[data-attr="platform-alerts-row-toggle-groups"]')?.click()
        await within(canvasElement).findByText('service_name=checkout severity_text=error')
    },
}

export const ListPaginatedGroupsExpanded: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/platform_alerts/': {
                    count: 51,
                    next: 'http://localhost/api/projects/1/platform_alerts/?limit=50&offset=50',
                    previous: null,
                    results: [CONFIGURATION, DISABLED_CONFIGURATION, GROUPED_CONFIGURATION, ...FILLER_CONFIGURATIONS],
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        await within(canvasElement).findByText('Errors per service above 100')
        canvasElement.querySelector<HTMLElement>('[data-attr="platform-alerts-row-toggle-groups"]')?.click()
        await within(canvasElement).findByText('service_name=checkout severity_text=error')
        await within(canvasElement).findByText('1-50 of 51 alerts')
    },
}

// Native clicks rather than userEvent, for the reason in DetailGroupedSnoozeMenuOpen.
export const ListRowMenuDisabledAlertOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/platform_alerts/': {
                    count: 2,
                    next: null,
                    previous: null,
                    results: [CONFIGURATION, DISABLED_LOGS_CONFIGURATION],
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(DISABLED_LOGS_CONFIGURATION.name)
        name.closest('tr')?.querySelector<HTMLElement>('[data-attr="platform-alerts-row-menu"]')?.click()
        await within(document.body).findByText('Enable alert')
        await userEvent.hover(
            document.body.querySelector<HTMLElement>('[data-attr="platform-alerts-row-snooze-1h"]') as HTMLElement
        )
        await within(document.body).findByText('Enable the alert first')
    },
}

export const ListRowMenuInsightAlertOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(DISABLED_CONFIGURATION.name)
        name.closest('tr')?.querySelector<HTMLElement>('[data-attr="platform-alerts-row-menu"]')?.click()
        await within(document.body).findByText('Enable alert')
        await userEvent.hover(
            document.body.querySelector<HTMLElement>('[data-attr="platform-alerts-row-toggle-enabled"]') as HTMLElement
        )
        await within(document.body).findByText('Change this alert in Insight')
    },
}

export const ListRowMenuSourceOwnedOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText(CONFIGURATION.name)
        name.closest('tr')?.querySelector<HTMLElement>('[data-attr="platform-alerts-row-menu"]')?.click()
        await within(document.body).findByText('Disable alert')
    },
}

export const ListRowMenuSnoozedAlertOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        const name = await within(canvasElement).findByText('p95 latency above 500 ms')
        name.closest('tr')?.querySelector<HTMLElement>('[data-attr="platform-alerts-row-menu"]')?.click()
        await within(document.body).findByText('Unsnooze')
    },
}

async function openGroupRowMenu(canvasElement: HTMLElement, group: string): Promise<void> {
    await within(canvasElement).findByText(GROUPED_CONFIGURATION.name)
    canvasElement.querySelector<HTMLElement>('[data-attr="platform-alerts-row-toggle-groups"]')?.click()
    await within(canvasElement).findByText(group)
    canvasElement.querySelector<HTMLElement>(`[aria-label="More options for ${group}"]`)?.click()
}

export const ListGroupMenuOpen: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        await openGroupRowMenu(canvasElement, 'service_name=checkout severity_text=error')
        await within(document.body).findByText('Snooze group for 1 week')
    },
}

export const ListGroupMenuUnsnooze: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    play: async ({ canvasElement }) => {
        await openGroupRowMenu(canvasElement, 'service_name=payments-api severity_text=error')
        await within(document.body).findByText('Unsnooze group')
    },
}

export const ListGroupMenuAlertSnoozed: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/platform_alerts/': {
                    count: 3,
                    next: null,
                    previous: null,
                    results: [
                        CONFIGURATION,
                        DISABLED_CONFIGURATION,
                        { ...GROUPED_CONFIGURATION, snooze_until: '2026-10-06T12:00:00Z' },
                    ],
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        await openGroupRowMenu(canvasElement, 'service_name=checkout severity_text=error')
        await userEvent.hover(await within(document.body).findByText('Snooze group for 1 hour'))
        await within(document.body).findByText('The whole alert is snoozed')
    },
}

export const ListGroupMenuSourceOwned: Story = {
    parameters: { pageUrl: urls.platformAlerts() },
    decorators: [
        mswDecorator({
            get: {
                '/api/projects/:team_id/platform_alerts/': {
                    count: 3,
                    next: null,
                    previous: null,
                    results: [CONFIGURATION, DISABLED_CONFIGURATION, { ...GROUPED_CONFIGURATION, owner: 'source' }],
                },
            },
        }),
    ],
    play: async ({ canvasElement }) => {
        await openGroupRowMenu(canvasElement, 'service_name=checkout severity_text=error')
        await userEvent.hover(await within(document.body).findByText('Snooze group for 1 hour'))
        await within(document.body).findByText('Logs manages this alert, so snooze the whole alert there')
    },
}

export const Detail: Story = {
    parameters: { pageUrl: urls.platformAlert(CONFIGURATION.id) },
}

export const DetailGrouped: Story = {
    parameters: { pageUrl: urls.platformAlert(GROUPED_CONFIGURATION.id) },
}

export const DetailInsightAlert: Story = {
    parameters: { pageUrl: urls.platformAlert(DISABLED_CONFIGURATION.id) },
}

export const DetailGroupedSnoozeMenuOpen: Story = {
    parameters: { pageUrl: urls.platformAlert(GROUPED_CONFIGURATION.id) },
    // Opens the menu of the snoozed group, so Unsnooze shows. A native click rather than userEvent:
    // userEvent wraps the event in `act`, which throws in the production React build the visual
    // regression runner uses.
    play: async ({ canvasElement }) => {
        await within(canvasElement).findAllByText('Snoozed')
        const triggers = canvasElement.querySelectorAll<HTMLElement>('[data-attr="platform-alert-group-snooze-menu"]')
        Array.from(triggers)
            .find((trigger) => trigger.textContent === 'Snoozed')
            ?.click()
        await within(document.body).findByText('Unsnooze')
    },
}

export const DetailRuleMetadataModalOpen: Story = {
    parameters: {
        pageUrl: urls.platformAlert(GROUPED_CONFIGURATION.id),
        testOptions: { snapshotBrowsers: [] },
    },
    play: async ({ canvasElement }) => {
        await within(canvasElement).findByText('Labels and annotations')
        canvasElement.querySelector<HTMLElement>('[data-attr="platform-alert-rule-metadata-edit"]')?.click()
        await within(document.body).findByText('Edit labels and annotations')
    },
}

export const Routing: Story = {
    parameters: {
        pageUrl: routingUrl(),
        featureFlags: [FEATURE_FLAGS.PLATFORM_ALERTS, FEATURE_FLAGS.PLATFORM_ALERTS_ROUTING],
    },
}

export const DetailWithRouting: Story = {
    parameters: {
        pageUrl: urls.platformAlert(ROUTED_CONFIGURATION.id),
        featureFlags: [FEATURE_FLAGS.PLATFORM_ALERTS, FEATURE_FLAGS.PLATFORM_ALERTS_ROUTING],
        testOptions: { snapshotBrowsers: [] },
    },
    play: async ({ canvasElement }) => {
        await within(canvasElement).findByText('Infra incidents')
    },
}

const DRAWER_PARAMETERS = {
    pageUrl: `${urls.platformAlerts()}?alert_id=${DRAWER_CONFIGURATION.id}`,
    featureFlags: [FEATURE_FLAGS.PLATFORM_ALERTS, FEATURE_FLAGS.PLATFORM_ALERTS_ROUTING],
    testOptions: { snapshotBrowsers: [] },
}

// The drawer keeps its tab in component state, so each story clicks it. A native click, for the reason in
// DetailGroupedSnoozeMenuOpen.
async function openDrawerTab(tab: string): Promise<void> {
    const body = within(document.body)
    await body.findByText(DRAWER_CONFIGURATION.name, { selector: '[data-attr="platform-alert-drawer"] *' })
    ;(await body.findByRole('tab', { name: tab })).click()
}

export const DrawerOverview: Story = {
    parameters: DRAWER_PARAMETERS,
    play: async () => {
        await within(document.body).findByText('Service: checkout')
    },
}

export const DrawerConfiguration: Story = {
    parameters: DRAWER_PARAMETERS,
    play: async () => {
        await openDrawerTab('Configuration')
        await within(document.body).findByText('https://example.com/runbooks/checkout')
    },
}

export const DrawerNotifications: Story = {
    parameters: DRAWER_PARAMETERS,
    play: async () => {
        await openDrawerTab('Notifications')
        await within(document.body).findByText('https://hooks.example.com/checkout')
        await within(document.body).findByText('Infra incidents')
    },
}

export const DrawerHistory: Story = {
    parameters: DRAWER_PARAMETERS,
    play: async () => {
        await openDrawerTab('History')
        await within(document.body).findAllByText('23')
    },
}
