import type { LemonInputSelectOption } from 'lib/lemon-ui/LemonInputSelect'

import {
    CyclotronJobFiltersType,
    HogFunctionType,
    IntegrationType,
    PropertyFilterType,
    PropertyOperator,
} from '~/types'

import type { VisionAlertConfigurationApi } from '../generated/api.schemas'

export const VISION_ALERT_NOTIFICATION_TYPE_SLACK = 'slack' as const
export const VISION_ALERT_NOTIFICATION_TYPE_WEBHOOK = 'webhook' as const

export type VisionAlertNotificationType =
    | typeof VISION_ALERT_NOTIFICATION_TYPE_SLACK
    | typeof VISION_ALERT_NOTIFICATION_TYPE_WEBHOOK

export type PendingVisionAlertNotification =
    | {
          type: typeof VISION_ALERT_NOTIFICATION_TYPE_SLACK
          slackWorkspaceId: number
          slackChannelId: string
          slackChannelName?: string
      }
    | {
          type: typeof VISION_ALERT_NOTIFICATION_TYPE_WEBHOOK
          webhookUrl: string
      }

export type VisionAlertDestinationGroup = {
    key: string
    type: VisionAlertNotificationType
    label: string
    hogFunctions: HogFunctionType[]
    enabled: boolean
}

function slackDestinationLabel(
    slackIntegrations: IntegrationType[] | undefined,
    workspaceId: number | undefined,
    channelName: string
): string {
    const workspaceName = slackIntegrations?.find((integration) => integration.id === workspaceId)?.display_name
    return `${workspaceName ?? 'Unknown workspace'} · ${channelName}`
}

export function pendingVisionAlertNotificationView(
    notification: PendingVisionAlertNotification,
    slackIntegrations: IntegrationType[] | undefined
): { title: string; detail?: string } {
    if (notification.type === VISION_ALERT_NOTIFICATION_TYPE_SLACK) {
        return {
            title: 'Slack',
            detail: slackDestinationLabel(
                slackIntegrations,
                notification.slackWorkspaceId,
                `#${notification.slackChannelName ?? 'channel'}`
            ),
        }
    }
    return { title: 'Webhook', detail: notification.webhookUrl }
}

// The alert predicate compares tag strings exactly, so an option's `label` stays the raw tag.
// Configured categories come first because they are the vocabulary the classifier picks from;
// the tags only seen in observations are freeform ones, and they follow in the order the stats
// endpoint sorted them.
export function alertTagOptions(configuredTags: string[], observedTags: string[]): LemonInputSelectOption[] {
    const options: LemonInputSelectOption[] = []
    const seen = new Set<string>()
    for (const tag of configuredTags) {
        if (!seen.has(tag)) {
            seen.add(tag)
            options.push({ key: tag, label: tag })
        }
    }
    for (const tag of observedTags) {
        if (!seen.has(tag)) {
            seen.add(tag)
            options.push({ key: tag, label: tag, tooltip: 'Freeform tag seen in observations' })
        }
    }
    return options
}

// Matches every HogFunction belonging to this alert regardless of event kind: the create
// endpoint fans out into one HogFunction per event kind, and the alert_id property alone
// identifies the whole group.
export function buildVisionAlertFilterConfig(alertId: string): CyclotronJobFiltersType {
    return {
        properties: [
            {
                key: 'alert_id',
                value: alertId,
                operator: PropertyOperator.Exact,
                type: PropertyFilterType.Event,
            },
        ],
    }
}

function stringInputValue(hf: HogFunctionType, name: string): string | undefined {
    const value = hf.inputs?.[name]?.value
    return typeof value === 'string' ? value : undefined
}

// `destinationIds` is the alert API's own grouping, one list of HogFunction IDs per destination.
// The API can return an input without its value, so grouping by URL alone would split a destination.
export function groupVisionAlertDestinations(
    hogFunctions: HogFunctionType[],
    slackIntegrations: IntegrationType[] | undefined,
    destinationIds: string[][] = []
): VisionAlertDestinationGroup[] {
    const groups = new Map<string, VisionAlertDestinationGroup>()
    for (const hf of hogFunctions) {
        const templateId = hf.template_id ?? hf.template?.id
        const slackWorkspaceValue = hf.inputs?.slack_workspace?.value as number | undefined
        const slackChannelValue = stringInputValue(hf, 'channel')
        const webhookUrl = stringInputValue(hf, 'url')

        let key: string
        let type: VisionAlertNotificationType
        let label: string
        if (templateId === 'template-slack') {
            type = VISION_ALERT_NOTIFICATION_TYPE_SLACK
            key = `slack:${slackWorkspaceValue ?? 'unknown'}:${slackChannelValue ?? hf.id}`
            const channelName = hf.name.match(/ → Slack (#\S+)$/)?.[1] ?? '#channel'
            label = slackDestinationLabel(slackIntegrations, slackWorkspaceValue, channelName)
        } else {
            type = VISION_ALERT_NOTIFICATION_TYPE_WEBHOOK
            key = `webhook:${webhookUrl ?? hf.id}`
            label = webhookUrl ?? hf.name.split(' → ').pop() ?? 'Webhook'
        }
        const listedIds = destinationIds.find((ids) => ids.includes(hf.id))
        if (listedIds) {
            key = `destination:${listedIds.join(',')}`
        }

        const existing = groups.get(key)
        if (existing) {
            existing.hogFunctions.push(hf)
            existing.enabled = existing.enabled || !!hf.enabled
        } else {
            groups.set(key, { key, type, label, hogFunctions: [hf], enabled: !!hf.enabled })
        }
    }
    return Array.from(groups.values())
}

export function conditionSummary(alert: VisionAlertConfigurationApi): string {
    if (alert.kind === 'match') {
        return 'every matching observation'
    }
    const metricLabel = alert.metric === 'avg_score' ? 'average score' : 'matching observations'
    const directionLabel = alert.direction === 'below' ? 'at or below' : 'at or above'
    const windowLabel = alert.window_days === 1 ? '24 hours' : `${alert.window_days} days`
    return `${metricLabel} ${directionLabel} ${alert.threshold} in the last ${windowLabel}`
}

export function selectionSummary(alert: VisionAlertConfigurationApi): string {
    const selection = (alert.selection ?? {}) as Record<string, unknown>
    const parts: string[] = []
    const verdict = selection.verdict as string[] | undefined
    const tags = selection.tags as string[] | undefined
    if (verdict?.length) {
        parts.push(`verdict ${verdict.join(', ')}`)
    }
    if (tags?.length) {
        parts.push(`tags ${tags.join(', ')}`)
    }
    if (selection.min_score !== undefined && selection.min_score !== null) {
        parts.push(`score ≥ ${selection.min_score}`)
    }
    if (selection.max_score !== undefined && selection.max_score !== null) {
        parts.push(`score ≤ ${selection.max_score}`)
    }
    return parts.length ? parts.join(', ') : 'all observations'
}
