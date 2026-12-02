import { pluralize } from 'lib/utils/strings'

import {
    ALERT_PAGERDUTY_REGION_OPTIONS,
    ALERT_PAGERDUTY_SEVERITY_OPTIONS,
    AlertNotificationUrlInput,
    AlertPagerDutyRegion,
    AlertPagerDutySeverity,
    pagerDutyPendingDetail,
} from 'products/alerts/frontend/components/AlertNotificationDestinationEditor'
import {
    platformAlertsDestinationsCreate,
    platformAlertsDestinationsDeleteCreate,
    platformAlertsDestinationsList,
} from 'products/alerts_platform/frontend/generated/api'
import {
    DestinationTypeEnumApi,
    PlatformAlertConfigurationSourceKindEnumApi,
    PlatformAlertCreateDestinationApi,
    PlatformAlertDestinationApi,
    PlatformAlertDestinationTypeEnumApi,
} from 'products/alerts_platform/frontend/generated/api.schemas'

/** One destination as an alert's page lists it. A product that keeps HogFunctions for its alerts adds theirs. */
export type AlertDestinationEntry = Omit<PlatformAlertDestinationApi, 'event_kinds'> & {
    hog_function_ids?: string[]
    message_customized?: boolean
}

// Mirrors the API's cap, so a new alert's pending destinations never exceed what its create can save.
export const MAX_DESTINATIONS_PER_ALERT = 5

/** The routes an alert's destinations are read and written through. */
export interface AlertDestinationsApi {
    /** The most destinations the routes accept on one alert, or undefined for no cap. */
    maxDestinations?: number
    list: (projectId: string, alertId: string) => Promise<AlertDestinationEntry[]>
    create: (projectId: string, alertId: string, destination: PlatformAlertCreateDestinationApi) => Promise<unknown>
    remove: (projectId: string, alertId: string, destination: AlertDestinationEntry) => Promise<unknown>
    /** Moves a stock destination onto HogFunctions whose message can be edited, and returns their ids. */
    customize?: (projectId: string, alertId: string, destination: AlertDestinationEntry) => Promise<string[]>
    /** Retires a customized destination's HogFunctions so it sends the standard message again. */
    reset?: (projectId: string, alertId: string, destination: AlertDestinationEntry) => Promise<unknown>
    /** Where a person edits the message of the HogFunctions `customize` returned. */
    messageEditorUrl?: (alertId: string, hogFunctionIds: string[]) => string
}

export const PLATFORM_DESTINATIONS_API: AlertDestinationsApi = {
    maxDestinations: MAX_DESTINATIONS_PER_ALERT,
    list: (projectId, alertId) => platformAlertsDestinationsList(projectId, alertId),
    create: (projectId, alertId, destination) => platformAlertsDestinationsCreate(projectId, alertId, destination),
    remove: (projectId, alertId, destination) =>
        platformAlertsDestinationsDeleteCreate(projectId, alertId, { destination_ids: [destination.id] }),
}

// The backend's DestinationType labels.
const TYPE_LABELS: Record<DestinationTypeEnumApi, string> = {
    slack: 'Slack',
    discord: 'Discord',
    webhook: 'Webhook',
    teams: 'Microsoft Teams',
    pagerduty: 'PagerDuty',
    incident_io: 'incident.io',
    email: 'Email',
    in_app: 'In-app notification',
}

export const DESTINATION_TYPE_OPTIONS: { label: string; value: PlatformAlertDestinationTypeEnumApi }[] = [
    PlatformAlertDestinationTypeEnumApi.Slack,
    PlatformAlertDestinationTypeEnumApi.Teams,
    PlatformAlertDestinationTypeEnumApi.Discord,
    PlatformAlertDestinationTypeEnumApi.Pagerduty,
    PlatformAlertDestinationTypeEnumApi.Webhook,
].map((value) => ({ label: TYPE_LABELS[value], value }))

export const NATIVE_RECIPIENT_DESTINATION_OPTIONS: typeof DESTINATION_TYPE_OPTIONS = [
    PlatformAlertDestinationTypeEnumApi.Email,
    PlatformAlertDestinationTypeEnumApi.InApp,
].map((value) => ({ label: TYPE_LABELS[value], value }))

export function isNativeRecipientDestination(type: PlatformAlertDestinationTypeEnumApi): boolean {
    return NATIVE_RECIPIENT_DESTINATION_OPTIONS.some(({ value }) => value === type)
}

export function supportsNativeRecipientDestinations(sourceKind: string, api?: AlertDestinationsApi): boolean {
    return (
        sourceKind === PlatformAlertConfigurationSourceKindEnumApi.ErrorTracking &&
        (api === undefined || api === PLATFORM_DESTINATIONS_API)
    )
}

const MAX_RECIPIENTS_PER_DESTINATION = 20

export function emailRecipientsError(userIds: number[], roleIds: string[]): string | undefined {
    const count = userIds.length + roleIds.length
    if (!count) {
        return 'Choose at least one project member or organization role.'
    }
    if (count > MAX_RECIPIENTS_PER_DESTINATION) {
        return `Choose at most ${MAX_RECIPIENTS_PER_DESTINATION} members and roles in total.`
    }
    return undefined
}

export function inAppUserIdsError(userIds: number[]): string | undefined {
    if (!userIds.length) {
        return 'Choose at least one project member.'
    }
    if (userIds.length > MAX_RECIPIENTS_PER_DESTINATION) {
        return `Choose at most ${MAX_RECIPIENTS_PER_DESTINATION} project members.`
    }
    return undefined
}

const URL_INPUTS: Partial<Record<PlatformAlertDestinationTypeEnumApi, AlertNotificationUrlInput>> = {
    [PlatformAlertDestinationTypeEnumApi.Teams]: {
        placeholder: 'https://prod-00.westus.logic.azure.com:443/workflows/...',
        helpText: 'Paste the URL from a Teams "Workflows" (Power Automate) or incoming webhook connector.',
    },
    [PlatformAlertDestinationTypeEnumApi.Discord]: {
        placeholder: 'https://discord.com/api/webhooks/...',
        helpText: 'Paste the webhook URL from the Discord channel settings, under Integrations.',
    },
    [PlatformAlertDestinationTypeEnumApi.Webhook]: { placeholder: 'https://example.com/webhook' },
}

export function destinationTypeLabel(type: DestinationTypeEnumApi): string {
    return TYPE_LABELS[type]
}

// The URL shapes the API accepts for each provider, so a URL it would refuse is caught before the alert is
// saved rather than failing when its destinations are added afterwards.
const TEAMS_URL_SHAPES: { host: RegExp; path: (path: string) => boolean }[] = [
    {
        host: /^(?:[a-z0-9-]+\.)+logic\.azure\.com$/,
        path: (path) => path.startsWith('/workflows/') && path.includes('/triggers/manual/paths/invoke'),
    },
    {
        host: /^(?:[a-z0-9-]+\.)+webhook\.office\.com$/,
        path: (path) => path.startsWith('/webhookb2/') && path.includes('/IncomingWebhook/'),
    },
    { host: /^(?:[a-z0-9-]+\.)+(?:powerautomate\.com|flow\.microsoft\.com)$/, path: (path) => path !== '/' },
    {
        host: /^(?:[a-z0-9-]+\.)+environment\.api\.powerplatform\.com$/,
        path: (path) => path.startsWith('/powerautomate/automations/direct/') && path.includes('/workflows/'),
    },
]

function parsedHttpsUrl(value: string): URL | null {
    try {
        const url = new URL(value)
        return url.protocol === 'https:' && !url.username && !url.password ? url : null
    } catch {
        return null
    }
}

// Teams and Discord URLs only ever use the default port. A generic webhook may run on any.
function usesDefaultPort(url: URL): boolean {
    return ['', '443'].includes(url.port)
}

export function destinationUrlError(type: PlatformAlertDestinationTypeEnumApi, value: string): string | undefined {
    const trimmed = value.trim()
    if (!trimmed) {
        return 'Enter a webhook URL'
    }
    const url = parsedHttpsUrl(trimmed)
    if (!url) {
        return 'Enter an https URL'
    }
    if (type === PlatformAlertDestinationTypeEnumApi.Discord) {
        return usesDefaultPort(url) && url.hostname === 'discord.com' && url.pathname.startsWith('/api/webhooks/')
            ? undefined
            : 'Enter a Discord webhook URL, starting https://discord.com/api/webhooks/'
    }
    if (type === PlatformAlertDestinationTypeEnumApi.Teams) {
        const host = url.hostname.toLowerCase()
        return usesDefaultPort(url) &&
            TEAMS_URL_SHAPES.some((shape) => shape.host.test(host) && shape.path(url.pathname))
            ? undefined
            : 'Enter the URL from a Teams workflow or incoming webhook'
    }
    return undefined
}

export function urlInputFor(type: PlatformAlertDestinationTypeEnumApi): AlertNotificationUrlInput | undefined {
    return URL_INPUTS[type]
}

function pagerDutyDetail(severity?: string, region?: string): string {
    const severityLabel = ALERT_PAGERDUTY_SEVERITY_OPTIONS.find((option) => option.value === severity)?.label
    const regionLabel = ALERT_PAGERDUTY_REGION_OPTIONS.find((option) => option.value === region)?.label
    return [severityLabel ?? severity, regionLabel ?? region].filter(Boolean).join(' · ')
}

// The path and query of a webhook URL carry its secret, so only the scheme and host are shown, as the API
// does for saved destinations.
export function redactedUrl(url: string | undefined): string | undefined {
    if (!url) {
        return undefined
    }
    try {
        return new URL(url).origin
    } catch {
        return undefined
    }
}

export interface DestinationDescription {
    title: string
    detail?: string
}

export function describeDestination(destination: AlertDestinationEntry): DestinationDescription {
    const title = destinationTypeLabel(destination.type)
    switch (destination.type) {
        case PlatformAlertDestinationTypeEnumApi.Email:
            return {
                title,
                detail: describeEmailRecipients(destination) ?? 'Replace this destination to choose members or roles.',
            }
        case PlatformAlertDestinationTypeEnumApi.InApp:
            return { title, detail: describeInAppRecipients(destination.in_app_user_ids) }
        case PlatformAlertDestinationTypeEnumApi.Slack:
            return { title, detail: `#${destination.slack_channel_name || destination.slack_channel_id || 'channel'}` }
        case PlatformAlertDestinationTypeEnumApi.Pagerduty:
            return {
                title,
                // The API returns only the key's last four characters.
                detail: [
                    `••••${destination.pagerduty_routing_key ?? ''}`,
                    pagerDutyDetail(destination.pagerduty_severity, destination.pagerduty_region),
                ].join(' · '),
            }
        default:
            return { title, detail: destination.webhook_url }
    }
}

function describeInAppRecipients(ids: number[] | undefined): string | undefined {
    if (!ids?.length) {
        return undefined
    }
    return ids.length === 1 ? '1 project member' : `${ids.length} project members`
}

function describeEmailRecipients(
    destination: Pick<PlatformAlertCreateDestinationApi, 'email_user_ids' | 'email_role_ids'>
): string | undefined {
    const members = destination.email_user_ids?.length ?? 0
    const roles = destination.email_role_ids?.length ?? 0
    return (
        [members && pluralize(members, 'project member'), roles && pluralize(roles, 'organization role')]
            .filter(Boolean)
            .join(' · ') || undefined
    )
}

export function describePendingDestination(destination: PlatformAlertCreateDestinationApi): DestinationDescription {
    const title = destinationTypeLabel(destination.type)
    switch (destination.type) {
        case PlatformAlertDestinationTypeEnumApi.Email:
            return { title, detail: describeEmailRecipients(destination) }
        case PlatformAlertDestinationTypeEnumApi.InApp:
            return { title, detail: describeInAppRecipients(destination.in_app_user_ids) }
        case PlatformAlertDestinationTypeEnumApi.Slack:
            return { title, detail: `#${destination.slack_channel_name ?? destination.slack_channel_id ?? 'channel'}` }
        case PlatformAlertDestinationTypeEnumApi.Pagerduty:
            return {
                title,
                detail: pagerDutyPendingDetail({
                    routingKey: destination.pagerduty_routing_key ?? '',
                    severity: (destination.pagerduty_severity ?? 'critical') as AlertPagerDutySeverity,
                    region: (destination.pagerduty_region ?? 'us') as AlertPagerDutyRegion,
                }),
            }
        default:
            return { title, detail: redactedUrl(destination.webhook_url) }
    }
}
