import { useActions, useValues } from 'kea'

import { IconEllipsis } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonMenu, LemonSwitch, LemonTable, LemonTableColumns } from '@posthog/lemon-ui'

import { urls } from 'scenes/urls'

import { PlatformAlertConfigurationApi } from 'products/alerts_platform/frontend/generated/api.schemas'
import { PlatformAlertDestinationIcons } from 'products/alerts_platform/frontend/PlatformAlertDestinationIcons'
import { configurationStatus } from 'products/alerts_platform/frontend/platformAlertFormat'
import { PlatformAlertStatusTag } from 'products/alerts_platform/frontend/PlatformAlertStatusTag'

import { ALERT_TRIGGER_LABELS, ALERTS_INTRO, alertTriggers } from './errorTrackingAlertForm'
import { errorTrackingPlatformAlertsLogic } from './errorTrackingPlatformAlertsLogic'

export interface ErrorTrackingAlertsListProps {
    projectId: string
    editDisabledReason: string | null
    showHistory: boolean
}

export function ErrorTrackingAlertsList({
    projectId,
    editDisabledReason,
    showHistory,
}: ErrorTrackingAlertsListProps): JSX.Element {
    const logic = errorTrackingPlatformAlertsLogic({ projectId })
    const { alerts, alertsLoading, loadFailed, updatingIds } = useValues(logic)
    const { loadAlerts, openEditor, confirmDelete, setAlertEnabled } = useActions(logic)

    if (loadFailed) {
        return (
            <LemonBanner
                type="error"
                action={{ children: 'Retry', onClick: () => loadAlerts(), loading: alertsLoading }}
            >
                Could not load Error tracking alerts.
            </LemonBanner>
        )
    }

    const columns: LemonTableColumns<PlatformAlertConfigurationApi> = [
        {
            title: 'Name',
            dataIndex: 'name',
            render: (_, alert) => (
                <div className="min-w-0">
                    <span className="break-all font-semibold" data-attr="error-tracking-platform-alert-name">
                        {alert.name}
                    </span>
                    <div className="text-secondary text-xs">
                        {alertTriggers(alert)
                            .map((trigger) => ALERT_TRIGGER_LABELS[trigger])
                            .join(', ')}
                    </div>
                </div>
            ),
        },
        {
            title: 'Status',
            render: (_, alert) => <PlatformAlertStatusTag status={configurationStatus(alert)} />,
        },
        {
            title: 'Destinations',
            render: (_, alert) => (
                <PlatformAlertDestinationIcons types={alert.destination_types} enabled={alert.enabled} />
            ),
        },
        {
            title: 'Enabled',
            render: (_, alert) => (
                <LemonSwitch
                    checked={alert.enabled}
                    onChange={(enabled) => setAlertEnabled(alert, enabled)}
                    disabledReason={editDisabledReason}
                    loading={updatingIds.has(alert.id)}
                    aria-label={`Enable ${alert.name}`}
                    data-attr="error-tracking-platform-alert-toggle"
                />
            ),
        },
        {
            width: 0,
            render: (_, alert) => (
                <LemonMenu
                    placement="bottom-end"
                    items={[
                        ...(showHistory
                            ? [{ label: 'View groups and history', to: urls.platformAlert(alert.id) }]
                            : []),
                        {
                            label: 'Edit',
                            onClick: () => openEditor(alert),
                            disabledReason: editDisabledReason,
                            'data-attr': 'error-tracking-platform-alert-edit',
                        },
                        {
                            label: 'Delete',
                            status: 'danger',
                            disabledReason: editDisabledReason,
                            onClick: () => confirmDelete(alert),
                            'data-attr': 'error-tracking-platform-alert-delete',
                        },
                    ]}
                >
                    <LemonButton
                        type="tertiary"
                        size="small"
                        icon={<IconEllipsis />}
                        aria-label={`More options for ${alert.name}`}
                        loading={updatingIds.has(alert.id)}
                    />
                </LemonMenu>
            ),
        },
    ]

    return (
        <div className="space-y-2">
            <p className="text-secondary m-0">{ALERTS_INTRO}</p>
            <div className="flex justify-end">
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={() => openEditor(null)}
                    disabledReason={editDisabledReason ?? (alerts === null ? 'Alerts are loading' : undefined)}
                    data-attr="error-tracking-platform-alert-new"
                >
                    New alert
                </LemonButton>
            </div>
            <LemonTable
                columns={columns}
                dataSource={alerts ?? []}
                rowKey="id"
                loading={alerts === null}
                loadingSkeletonRows={3}
                emptyState="No alerts yet. Create one to get notified when an issue changes."
                size="small"
                nouns={['alert', 'alerts']}
            />
        </div>
    )
}
