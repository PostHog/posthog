import { ReactNode } from 'react'

import { LemonSelectOptionLeaf, LemonTagType } from '@posthog/lemon-ui'

interface AlertNotificationDestinationIconAction {
    kind: 'icon'
    url: string
    tooltip: string
    targetBlank?: boolean
}

interface AlertNotificationDestinationButtonAction {
    kind: 'button'
    label: string
    url?: string
    disabledReason?: string
    dataAttr?: string
}

/** Customize a destination's message, or go back to the standard one. */
export interface AlertNotificationDestinationMessageAction {
    label: string
    tooltip: string
    onClick: () => void
    loading?: boolean
    dataAttr: string
}

export interface AlertNotificationDestinationView {
    key: string
    title: ReactNode
    detail?: ReactNode
    tags?: { label: string; type?: LemonTagType; tooltip?: string }[]
    viewAction?: AlertNotificationDestinationIconAction | AlertNotificationDestinationButtonAction
    messageAction?: AlertNotificationDestinationMessageAction
    onDelete: () => void
    deleting?: boolean
}

export interface PendingAlertNotificationDestinationView {
    key: string
    title: ReactNode
    detail?: ReactNode
    onRemove: () => void
}

export interface AlertDestinationListProps {
    loading: boolean
    existing: AlertNotificationDestinationView[]
    pending: PendingAlertNotificationDestinationView[]
    pendingTooltip?: string
}

export interface AlertNotificationUrlInput {
    placeholder: string
    helpText?: ReactNode
}

export type AlertPagerDutySeverity = 'critical' | 'error' | 'warning' | 'info'
export type AlertPagerDutyRegion = 'us' | 'eu'

export const ALERT_PAGERDUTY_SEVERITY_OPTIONS: LemonSelectOptionLeaf<AlertPagerDutySeverity>[] = [
    { value: 'critical', label: 'Critical' },
    { value: 'error', label: 'Error' },
    { value: 'warning', label: 'Warning' },
    { value: 'info', label: 'Info' },
]

export const ALERT_PAGERDUTY_REGION_OPTIONS: LemonSelectOptionLeaf<AlertPagerDutyRegion>[] = [
    { value: 'us', label: 'US' },
    { value: 'eu', label: 'EU' },
]

// Mirrors the backend check, so a mistyped key is caught before the alert is saved instead
// of failing in the background after it.
export const PAGERDUTY_ROUTING_KEY_PATTERN = /^[A-Za-z0-9]{32}$/

export function pagerDutyRoutingKeyError(routingKey: string): string | undefined {
    if (!routingKey.trim()) {
        return 'Enter the PagerDuty integration key'
    }
    return PAGERDUTY_ROUTING_KEY_PATTERN.test(routingKey.trim())
        ? undefined
        : 'The integration key is 32 letters and digits'
}

export function pagerDutyPendingDetail(notification: {
    routingKey: string
    severity: AlertPagerDutySeverity
    region: AlertPagerDutyRegion
}): string {
    const severity = ALERT_PAGERDUTY_SEVERITY_OPTIONS.find((option) => option.value === notification.severity)
    const region = ALERT_PAGERDUTY_REGION_OPTIONS.find((option) => option.value === notification.region)
    return `••••${notification.routingKey.slice(-4)} · ${severity?.label ?? notification.severity} · ${region?.label ?? notification.region}`
}

export interface AlertNotificationPagerDutyInput {
    routingKey: string
    onRoutingKeyChange: (value: string) => void
    severity: AlertPagerDutySeverity
    onSeverityChange: (value: AlertPagerDutySeverity) => void
    region: AlertPagerDutyRegion
    onRegionChange: (value: AlertPagerDutyRegion) => void
}
