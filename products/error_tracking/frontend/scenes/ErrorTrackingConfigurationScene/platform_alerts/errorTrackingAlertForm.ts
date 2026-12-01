import { pluralize } from 'lib/utils/strings'

import { AnyPropertyFilter, EventPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import {
    DESTINATION_TYPE_OPTIONS,
    NATIVE_RECIPIENT_DESTINATION_OPTIONS,
} from 'products/alerts_platform/frontend/destinations/platformAlertDestinations'
import {
    ErrorTrackingPlatformAlertConfigurationCreateApi,
    ErrorTrackingPlatformAlertTriggerApi,
    GroupingModeEnumApi,
    PlatformAlertConfigurationApi,
    PlatformAlertConfigurationSourceKindEnumApi,
    PlatformAlertDestinationTypeEnumApi,
} from 'products/alerts_platform/frontend/generated/api.schemas'

export const ERROR_TRACKING_SOURCE = PlatformAlertConfigurationSourceKindEnumApi.ErrorTracking
const SUPPORTED_DESTINATION_TYPES = new Set<PlatformAlertDestinationTypeEnumApi>([
    PlatformAlertDestinationTypeEnumApi.Slack,
    PlatformAlertDestinationTypeEnumApi.Teams,
    PlatformAlertDestinationTypeEnumApi.Discord,
    PlatformAlertDestinationTypeEnumApi.Webhook,
    PlatformAlertDestinationTypeEnumApi.Email,
    PlatformAlertDestinationTypeEnumApi.InApp,
])
export const ERROR_TRACKING_DESTINATION_TYPES = [
    ...DESTINATION_TYPE_OPTIONS,
    ...NATIVE_RECIPIENT_DESTINATION_OPTIONS,
].filter(({ value }) => SUPPORTED_DESTINATION_TYPES.has(value))

export const ALERTS_INTRO =
    'Existing notifications stay under Alerting. These alerts do not support issue spikes, PagerDuty, or incident.io.'
export const ALERT_DESTINATION_DESCRIPTION = 'Send matching issue changes and alert errors to these destinations.'

export const ALERT_TRIGGER_LABELS: Record<ErrorTrackingPlatformAlertTriggerApi, string> = {
    [ErrorTrackingPlatformAlertTriggerApi.IssueCreated]: 'Issue created',
    [ErrorTrackingPlatformAlertTriggerApi.IssueReopened]: 'Issue reopened',
    [ErrorTrackingPlatformAlertTriggerApi.IssueAssigned]: 'Issue assigned',
}

export const ALERT_TRIGGERS = Object.values(ErrorTrackingPlatformAlertTriggerApi)
export const ISSUE_FILTER_KEYS = ['name', 'severity', 'assignee', 'first_seen']
export const UNSUPPORTED_FILTER_KEYS = ['description', 'issue_description', 'fingerprint']

export const MAX_ALERT_NAME_LENGTH = 255
export const MAX_ALERT_COOLDOWN = 2147483647

export const ALERT_EDITOR_PAGE_TITLES = {
    filters: 'Triggers and filters',
    destinations: 'Add destination',
    advanced: 'Advanced options',
}
export type AlertEditorView = 'overview' | keyof typeof ALERT_EDITOR_PAGE_TITLES

export interface ErrorTrackingAlertForm {
    name: string
    enabled: boolean
    triggers: ErrorTrackingPlatformAlertTriggerApi[]
    properties: AnyPropertyFilter[]
    cooldownMinutes: number | undefined
}

export function alertCriteriaSummary(form: ErrorTrackingAlertForm): string {
    return `${pluralize(form.triggers.length, 'trigger')} · ${pluralize(form.properties.length, 'filter')}`
}

export function alertTriggers(alert: PlatformAlertConfigurationApi): ErrorTrackingPlatformAlertTriggerApi[] {
    const condition = alert.source_config.condition as { triggers?: unknown } | undefined
    const triggers = condition?.triggers
    return Array.isArray(triggers) ? ALERT_TRIGGERS.filter((trigger) => triggers.includes(trigger)) : []
}

export function alertFormDefaults(alert: PlatformAlertConfigurationApi | null): ErrorTrackingAlertForm {
    const filters = alert?.source_config.filters as { properties?: Omit<EventPropertyFilter, 'type'>[] } | undefined
    return {
        name: alert?.name ?? '',
        enabled: alert?.enabled ?? true,
        triggers: alert ? alertTriggers(alert) : [...ALERT_TRIGGERS],
        properties: (filters?.properties ?? []).map((filter) =>
            ISSUE_FILTER_KEYS.includes(filter.key)
                ? { ...filter, type: PropertyFilterType.ErrorTrackingIssue }
                : { ...filter, type: PropertyFilterType.Event }
        ),
        cooldownMinutes: alert?.cooldown_minutes ?? 0,
    }
}

export function alertFormErrors(form: ErrorTrackingAlertForm): Partial<Record<keyof ErrorTrackingAlertForm, string>> {
    const errors: Partial<Record<keyof ErrorTrackingAlertForm, string>> = {}
    if (!form.name.trim()) {
        errors.name = 'Enter an alert name.'
    }
    if (form.name.trim().length > MAX_ALERT_NAME_LENGTH) {
        errors.name = 'Enter an alert name of 255 characters or fewer.'
    }
    if (form.triggers.length === 0) {
        errors.triggers = 'Select at least one issue change.'
    }
    if (
        form.cooldownMinutes !== undefined &&
        (!Number.isInteger(form.cooldownMinutes) ||
            form.cooldownMinutes < 0 ||
            form.cooldownMinutes > MAX_ALERT_COOLDOWN)
    ) {
        errors.cooldownMinutes = 'Enter a whole number of minutes from 0 to 2,147,483,647.'
    }
    if (
        form.properties.some((filter) => {
            if (
                (filter.type !== PropertyFilterType.Event && filter.type !== PropertyFilterType.ErrorTrackingIssue) ||
                !filter.key ||
                UNSUPPORTED_FILTER_KEYS.includes(filter.key) ||
                (filter.type === PropertyFilterType.ErrorTrackingIssue && !ISSUE_FILTER_KEYS.includes(filter.key))
            ) {
                return true
            }
            const { operator, value } = filter
            return (
                operator !== PropertyOperator.IsSet &&
                operator !== PropertyOperator.IsNotSet &&
                (value == null || (Array.isArray(value) && value.length === 0))
            )
        })
    ) {
        errors.properties = 'Complete or remove any unfinished filters.'
    }
    return errors
}

export function alertEditPayload(form: ErrorTrackingAlertForm): ErrorTrackingPlatformAlertConfigurationCreateApi {
    return {
        source_kind: ERROR_TRACKING_SOURCE,
        name: form.name.trim(),
        enabled: form.enabled,
        source_config: {
            condition: { triggers: form.triggers },
            filters: { properties: form.properties.map((filter) => ({ ...filter, type: PropertyFilterType.Event })) },
        },
        cooldown_minutes: form.cooldownMinutes ?? 0,
    }
}

export function alertCreatePayload(form: ErrorTrackingAlertForm): ErrorTrackingPlatformAlertConfigurationCreateApi {
    return {
        ...alertEditPayload(form),
        grouping: { mode: GroupingModeEnumApi.ByResultLabels, keys: ['issue_id'] },
        evaluation_periods: 1,
        datapoints_to_alarm: 1,
    }
}
