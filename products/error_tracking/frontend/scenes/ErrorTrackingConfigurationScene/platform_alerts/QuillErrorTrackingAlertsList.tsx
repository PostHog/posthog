import { useActions, useValues } from 'kea'

import { IconEllipsis } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemGroup,
    ItemTitle,
    Skeleton,
    Switch,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { PlatformAlertDestinationIcons } from 'products/alerts_platform/frontend/PlatformAlertDestinationIcons'
import { configurationStatus } from 'products/alerts_platform/frontend/platformAlertFormat'
import { PlatformAlertStateLabel } from 'products/alerts_platform/frontend/PlatformAlertStateLabel'

import { ALERT_TRIGGER_LABELS, ALERTS_INTRO, alertTriggers } from './errorTrackingAlertForm'
import { ErrorTrackingAlertsListProps } from './ErrorTrackingAlertsList'
import { errorTrackingPlatformAlertsLogic } from './errorTrackingPlatformAlertsLogic'

export function QuillErrorTrackingAlertsList({
    projectId,
    editDisabledReason,
    showHistory,
}: ErrorTrackingAlertsListProps): JSX.Element {
    const logic = errorTrackingPlatformAlertsLogic({ projectId })
    const { alerts, alertsLoading, loadFailed, updatingIds } = useValues(logic)
    const { loadAlerts, openEditor, confirmDelete, setAlertEnabled } = useActions(logic)

    if (loadFailed) {
        return (
            <Item tone="destructive" size="sm">
                <ItemContent>
                    <ItemDescription>Could not load Error tracking alerts.</ItemDescription>
                </ItemContent>
                <ItemActions>
                    <Button variant="outline" onClick={() => loadAlerts()} loading={alertsLoading}>
                        Retry
                    </Button>
                </ItemActions>
            </Item>
        )
    }

    return (
        <div className="flex flex-col gap-2">
            <Text variant="muted" size="sm">
                {ALERTS_INTRO}
            </Text>
            <div className="flex justify-end">
                <Button
                    variant="primary"
                    size="sm"
                    onClick={() => openEditor(null)}
                    disabledReason={editDisabledReason ?? (alerts === null ? 'Alerts are loading' : undefined)}
                    data-attr="error-tracking-platform-alert-new"
                >
                    New alert
                </Button>
            </div>
            {alerts === null ? (
                <Skeleton className="h-20" aria-label="Loading alerts" />
            ) : alerts.length === 0 ? (
                <Text variant="muted">No alerts yet. Create one to get notified when an issue changes.</Text>
            ) : (
                <ItemGroup className="gap-2">
                    {alerts.map((alert) => {
                        const updating = updatingIds.has(alert.id)
                        return (
                            <Item key={alert.id} variant="outline" size="sm" className="flex-wrap">
                                <ItemContent className="min-w-0">
                                    <ItemTitle className="break-all" data-attr="error-tracking-platform-alert-name">
                                        {alert.name}
                                    </ItemTitle>
                                    <ItemDescription>
                                        {alertTriggers(alert)
                                            .map((trigger) => ALERT_TRIGGER_LABELS[trigger])
                                            .join(', ')}
                                    </ItemDescription>
                                </ItemContent>
                                <ItemActions className="flex-wrap">
                                    <PlatformAlertDestinationIcons
                                        types={alert.destination_types}
                                        enabled={alert.enabled}
                                    />
                                    <PlatformAlertStateLabel status={configurationStatus(alert)} />
                                    <Switch
                                        checked={alert.enabled}
                                        onCheckedChange={(enabled) => setAlertEnabled(alert, enabled)}
                                        disabledReason={
                                            editDisabledReason ?? (updating ? 'Updating the alert' : undefined)
                                        }
                                        aria-label={`Enable ${alert.name}`}
                                        data-attr="error-tracking-platform-alert-toggle"
                                    />
                                    <DropdownMenu>
                                        <DropdownMenuTrigger
                                            render={
                                                <Button
                                                    variant="default"
                                                    size="icon-sm"
                                                    aria-label={`More options for ${alert.name}`}
                                                    loading={updating}
                                                />
                                            }
                                        >
                                            <IconEllipsis />
                                        </DropdownMenuTrigger>
                                        <DropdownMenuContent align="end">
                                            {showHistory && (
                                                <DropdownMenuItem
                                                    render={<LinkPrimitive to={urls.platformAlert(alert.id)} />}
                                                >
                                                    View groups and history
                                                </DropdownMenuItem>
                                            )}
                                            <DropdownMenuItem
                                                onClick={() => openEditor(alert)}
                                                disabledReason={editDisabledReason ?? undefined}
                                                data-attr="error-tracking-platform-alert-edit"
                                            >
                                                Edit
                                            </DropdownMenuItem>
                                            <DropdownMenuItem
                                                variant="destructive"
                                                onClick={() => confirmDelete(alert)}
                                                disabledReason={editDisabledReason ?? undefined}
                                                data-attr="error-tracking-platform-alert-delete"
                                            >
                                                Delete
                                            </DropdownMenuItem>
                                        </DropdownMenuContent>
                                    </DropdownMenu>
                                </ItemActions>
                            </Item>
                        )
                    })}
                </ItemGroup>
            )}
        </div>
    )
}
