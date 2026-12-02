import { BindLogic, useValues } from 'kea'

import { LemonTable, LemonTableColumns, LemonTag, LemonTagType } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'

import { AlertEditorSection } from 'products/alerts/frontend/components/AlertEditor'
import {
    AlertEvaluationHistoryChart,
    AlertEvaluationHistoryPoint,
} from 'products/alerts/frontend/components/AlertEvaluationHistoryChart'
import type {
    BillingAlertConfigurationApi,
    BillingAlertEventApi,
} from 'products/billing/frontend/generated/api.schemas'

import { formatUsd, metricLabel } from './billingAlertDisplay'
import { billingAlertHistoryLogic } from './billingAlertHistoryLogic'

const MAX_EVENTS = 100

export function historyPoint(
    alert: BillingAlertConfigurationApi,
    event: BillingAlertEventApi
): AlertEvaluationHistoryPoint | null {
    if (event.kind !== 'check' || event.value === null) {
        return null
    }
    const threshold = Number(alert.threshold_value)
    return {
        label: dayjs(event.occurred_at).format('MMM D, HH:mm'),
        value: event.value,
        firedAtTime: event.state === 'firing' && event.previous_state !== 'firing',
        wouldFireUnderCurrentConfiguration: Number.isFinite(threshold) ? event.value >= threshold : null,
    }
}

const CHANGE_LABELS: Record<Exclude<BillingAlertEventApi['kind'], 'check'>, string> = {
    enable: 'Turned on',
    disable: 'Paused',
    snooze: 'Muted',
    unsnooze: 'Unmuted',
    reset: 'Reset',
    config_change: 'Edited',
}

export function eventTag(event: BillingAlertEventApi): { label: string; type: LemonTagType } {
    if (event.kind !== 'check') {
        return { label: CHANGE_LABELS[event.kind], type: 'default' }
    }
    if (event.error_message) {
        return { label: 'Check failed', type: 'warning' }
    }
    if (event.state === 'firing') {
        return { label: 'Fired', type: 'danger' }
    }
    if (event.previous_state === 'firing') {
        return { label: 'Resolved', type: 'success' }
    }
    return { label: 'Check', type: 'default' }
}

export function BillingAlertHistory({ alert }: { alert: BillingAlertConfigurationApi }): JSX.Element {
    return (
        <BindLogic logic={billingAlertHistoryLogic} props={{ alertId: alert.id }}>
            <BillingAlertHistoryContent alert={alert} />
        </BindLogic>
    )
}

function BillingAlertHistoryContent({ alert }: { alert: BillingAlertConfigurationApi }): JSX.Element {
    const { events, eventsLoading } = useValues(billingAlertHistoryLogic)
    const points = (events ?? [])
        .slice()
        .reverse()
        .map((event) => historyPoint(alert, event))
        .filter((point): point is AlertEvaluationHistoryPoint => point !== null)
    const columns: LemonTableColumns<BillingAlertEventApi> = [
        {
            title: 'Event',
            render: (_, event) => {
                const tag = eventTag(event)
                return <LemonTag type={tag.type}>{tag.label}</LemonTag>
            },
        },
        {
            title: 'When',
            render: (_, event) => <TZLabel time={event.occurred_at} formatDate="MMM D" formatTime="HH:mm:ss" />,
        },
        {
            title: 'Value',
            render: (_, event) => (event.kind === 'check' ? formatUsd(event.value) : null),
        },
        {
            title: 'Detail',
            render: (_, event) => <span className="text-xs text-secondary">{event.error_message}</span>,
        },
    ]

    return (
        <AlertEditorSection
            title="History"
            description="Checks from the last 30 days that changed the alert's state or failed, and changes made to the alert."
        >
            <div data-attr="billing-alert-history" className="space-y-4">
                {points.length > 0 ? (
                    <AlertEvaluationHistoryChart
                        points={points}
                        valueLabel={metricLabel(alert.metric)}
                        thresholds={[
                            {
                                direction: 'upper',
                                value: Number(alert.threshold_value),
                                label: formatUsd(alert.threshold_value),
                            },
                        ]}
                        historyLimit={MAX_EVENTS}
                        evaluationsTotal={points.length}
                        evaluationNoun="check"
                        tableAvailable
                        formatValue={formatUsd}
                    />
                ) : null}
                <LemonTable
                    columns={columns}
                    dataSource={events ?? []}
                    rowKey={(event, index) => `${index}-${event.kind}-${event.occurred_at}`}
                    loading={eventsLoading}
                    size="small"
                    emptyState="No checks have changed this alert's state yet."
                    nouns={['event', 'events']}
                />
            </div>
        </AlertEditorSection>
    )
}
