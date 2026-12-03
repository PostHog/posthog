import { pluralize } from 'lib/utils/strings'

import {
    PlatformAlertCreateDestinationApi,
    PlatformAlertDestinationApi,
    PlatformAlertDestinationTypeEnumApi,
} from 'products/alerts_platform/frontend/generated/api.schemas'

export const MAX_ALERT_DESTINATIONS = 5

export const ERROR_TRACKING_DESTINATION_TYPES = [
    { value: PlatformAlertDestinationTypeEnumApi.Slack, label: 'Slack' },
    { value: PlatformAlertDestinationTypeEnumApi.Teams, label: 'Microsoft Teams' },
    { value: PlatformAlertDestinationTypeEnumApi.Discord, label: 'Discord' },
    { value: PlatformAlertDestinationTypeEnumApi.Webhook, label: 'Webhook' },
    { value: PlatformAlertDestinationTypeEnumApi.Email, label: 'Email' },
    { value: PlatformAlertDestinationTypeEnumApi.InApp, label: 'In-app notification' },
]

export interface ErrorTrackingAlertRecipientSelection {
    userIds: number[]
    roleIds: string[]
}

export function recipientSelectionError(selection: ErrorTrackingAlertRecipientSelection): string | undefined {
    const count = selection.userIds.length + selection.roleIds.length
    if (!count) {
        return 'Choose at least one project member or organization role.'
    }
    if (count > 20) {
        return 'Choose at most 20 members and roles in total.'
    }
    return undefined
}

export function destinationUrlInput(
    type: PlatformAlertDestinationTypeEnumApi
): { placeholder: string; helpText?: string } | undefined {
    switch (type) {
        case 'teams':
            return {
                placeholder: 'https://prod-00.westus.logic.azure.com:443/workflows/...',
                helpText: 'Paste the URL from a Teams workflow or incoming webhook connector.',
            }
        case 'discord':
            return {
                placeholder: 'https://discord.com/api/webhooks/...',
                helpText: 'Paste the webhook URL from the Discord channel settings, under Integrations.',
            }
        case 'webhook':
            return { placeholder: 'https://example.com/webhook' }
        default:
            return undefined
    }
}

const TEAMS_URL_SHAPES = [
    {
        host: /^(?:[a-z0-9-]+\.)+logic\.azure\.com$/,
        path: (path: string) => path.startsWith('/workflows/') && path.includes('/triggers/manual/paths/invoke'),
    },
    {
        host: /^(?:[a-z0-9-]+\.)+webhook\.office\.com$/,
        path: (path: string) => path.startsWith('/webhookb2/') && path.includes('/IncomingWebhook/'),
    },
    { host: /^(?:[a-z0-9-]+\.)+(?:powerautomate\.com|flow\.microsoft\.com)$/, path: (path: string) => path !== '/' },
    {
        host: /^(?:[a-z0-9-]+\.)+environment\.api\.powerplatform\.com$/,
        path: (path: string) => path.startsWith('/powerautomate/automations/direct/') && path.includes('/workflows/'),
    },
]

export function destinationUrlError(type: PlatformAlertDestinationTypeEnumApi, value: string): string | undefined {
    if (!value.trim()) {
        return 'Enter a webhook URL'
    }
    let url: URL
    try {
        url = new URL(value.trim())
    } catch {
        return 'Enter an https URL'
    }
    if (url.protocol !== 'https:' || url.username || url.password) {
        return 'Enter an https URL'
    }
    if (
        type === 'discord' &&
        (url.port || url.hostname !== 'discord.com' || !url.pathname.startsWith('/api/webhooks/'))
    ) {
        return 'Enter a Discord webhook URL, starting https://discord.com/api/webhooks/'
    }
    if (
        type === 'teams' &&
        (url.port || !TEAMS_URL_SHAPES.some(({ host, path }) => host.test(url.hostname) && path(url.pathname)))
    ) {
        return 'Enter the URL from a Teams workflow or incoming webhook'
    }
    return undefined
}

export function describeDestination(destination: PlatformAlertDestinationApi | PlatformAlertCreateDestinationApi): {
    title: string
    detail?: string
} {
    const title =
        ERROR_TRACKING_DESTINATION_TYPES.find(({ value }) => value === destination.type)?.label ?? destination.type
    if (destination.type === 'email' || destination.type === 'in_app') {
        const members =
            (destination.type === 'email' ? destination.email_user_ids : destination.in_app_user_ids)?.length ?? 0
        const roles =
            (destination.type === 'email' ? destination.email_role_ids : destination.in_app_role_ids)?.length ?? 0
        return {
            title,
            detail:
                [members && pluralize(members, 'project member'), roles && pluralize(roles, 'organization role')]
                    .filter(Boolean)
                    .join(' · ') ||
                (destination.type === 'email' ? 'Replace this destination to choose members or roles.' : undefined),
        }
    }
    if (destination.type === 'slack') {
        return { title, detail: `#${destination.slack_channel_name || destination.slack_channel_id || 'channel'}` }
    }
    // Webhook paths and query parameters can contain credentials, including in an unsaved draft.
    try {
        return { title, detail: destination.webhook_url ? new URL(destination.webhook_url).origin : undefined }
    } catch {
        return { title }
    }
}
