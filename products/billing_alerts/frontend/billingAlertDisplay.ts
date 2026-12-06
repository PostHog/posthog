import type {
    BillingAlertConfigurationApi,
    BillingAlertDestinationTypeEnumApi,
    BillingAlertConfigurationMetricEnumApi,
} from 'products/billing/frontend/generated/api.schemas'

export function metricLabel(metric: BillingAlertConfigurationMetricEnumApi | undefined): string {
    return metric === 'projected_spend' ? 'Projected period spend' : 'Current period spend'
}

/** Billing alert amounts are USD by definition. */
export function formatUsd(value: string | number | null | undefined): string {
    if (value === null || value === undefined) {
        return '–'
    }
    const number = Number(value)
    if (!Number.isFinite(number)) {
        return String(value)
    }
    return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 2 }).format(
        number
    )
}

export function thresholdDescription(alert: BillingAlertConfigurationApi): string {
    return `Above ${formatUsd(alert.threshold_value)}`
}

export function stateLabel(alert: BillingAlertConfigurationApi): string {
    if (alert.state === 'broken') {
        return 'Broken'
    }
    if (!alert.enabled) {
        return 'Paused'
    }
    if (alert.state === 'snoozed') {
        return 'Muted'
    }
    return alert.state.replaceAll('_', ' ')
}

export function stateTagType(alert: BillingAlertConfigurationApi): 'success' | 'danger' | 'warning' | 'muted' {
    if (alert.state === 'broken' || alert.state === 'firing') {
        return 'danger'
    }
    if (!alert.enabled) {
        return 'muted'
    }
    if (alert.state === 'errored' || alert.state === 'snoozed') {
        return 'warning'
    }
    return 'success'
}

export function destinationLabel(type: BillingAlertDestinationTypeEnumApi): string {
    if (type === 'slack') {
        return 'Slack'
    }
    if (type === 'teams') {
        return 'Microsoft Teams'
    }
    return 'Webhook'
}
