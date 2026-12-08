import { useActions, useValues } from 'kea'

import { IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemGroup,
    ItemTitle,
    Skeleton,
} from '@posthog/quill'

import { describeDestination } from './errorTrackingAlertDestinations'
import {
    errorTrackingAlertDestinationsLogic,
    type ErrorTrackingAlertDestinationsLogicProps,
} from './errorTrackingAlertDestinationsLogic'

export function QuillErrorTrackingAlertDestinationList(
    props: ErrorTrackingAlertDestinationsLogicProps
): JSX.Element | null {
    const logic = errorTrackingAlertDestinationsLogic(props)
    const {
        alertId,
        destinations,
        pendingDestinations,
        savingDestinations,
        deletingDestinationIds,
        loadFailed,
        destinationErrors,
    } = useValues(logic)
    const { loadDestinations, deleteDestination, removePendingDestination, createPendingDestinations } =
        useActions(logic)

    if (alertId && destinations === null && !loadFailed) {
        return (
            <div className="flex flex-col gap-2">
                <Skeleton className="h-8" />
                <Skeleton className="h-8" />
            </div>
        )
    }

    if (loadFailed) {
        return (
            <Item tone="destructive" size="sm" role="alert">
                <ItemContent>
                    <ItemDescription>Couldn't load this alert's destinations.</ItemDescription>
                </ItemContent>
                <ItemActions>
                    <Button type="button" variant="outline" onClick={() => loadDestinations()}>
                        Try again
                    </Button>
                </ItemActions>
            </Item>
        )
    }

    const hasDestinations = !!(destinations?.length || pendingDestinations.length)
    if (!hasDestinations && !destinationErrors.length) {
        return null
    }

    const busyReason =
        savingDestinations || deletingDestinationIds.size > 0 ? 'Wait for the current changes to finish' : undefined

    return (
        <div className="flex flex-col gap-2">
            {destinationErrors.map((error, index) => (
                <Item key={index} tone="destructive" size="sm" role="alert">
                    <ItemContent>
                        <ItemDescription>{error}</ItemDescription>
                    </ItemContent>
                </Item>
            ))}
            {props.alertId &&
                alertId &&
                pendingDestinations.length > 0 &&
                (destinationErrors.length > 0 || savingDestinations) && (
                    <Button
                        type="button"
                        variant="outline"
                        className="self-start"
                        loading={savingDestinations}
                        disabledReason={busyReason}
                        onClick={() => createPendingDestinations(alertId)}
                        data-attr="error-tracking-platform-alert-retry-destinations"
                    >
                        Retry destinations
                    </Button>
                )}
            {hasDestinations && (
                <ItemGroup>
                    {destinations?.map((destination) => {
                        const { title, detail } = describeDestination(destination)
                        const deleting = deletingDestinationIds.has(destination.id)
                        return (
                            <Item key={destination.id} variant="outline" size="sm" role="listitem">
                                <ItemContent className="min-w-0">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <ItemTitle className="truncate">{title}</ItemTitle>
                                        {!destination.enabled && <Badge>Paused</Badge>}
                                    </div>
                                    {detail && <ItemDescription className="truncate">{detail}</ItemDescription>}
                                </ItemContent>
                                <ItemActions>
                                    <Button
                                        type="button"
                                        variant="destructive-outline"
                                        size="icon-sm"
                                        aria-label="Delete notification"
                                        tooltip="Delete notification"
                                        onClick={() => deleteDestination(destination)}
                                        loading={deleting}
                                        disabledReason={deleting ? 'Deleting notification' : busyReason}
                                        data-attr="platform-alert-delete-destination"
                                    >
                                        <IconTrash />
                                    </Button>
                                </ItemActions>
                            </Item>
                        )
                    })}
                    {pendingDestinations.map((destination, index) => {
                        const { title, detail } = describeDestination(destination)
                        return (
                            <Item key={`${destination.type}-${index}`} variant="outline" size="sm" role="listitem">
                                <ItemContent className="min-w-0">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <ItemTitle className="truncate">{title}</ItemTitle>
                                        <Badge variant="warning">Pending</Badge>
                                    </div>
                                    {detail && <ItemDescription className="truncate">{detail}</ItemDescription>}
                                </ItemContent>
                                <ItemActions>
                                    <Button
                                        type="button"
                                        variant="destructive-outline"
                                        size="icon-sm"
                                        aria-label="Remove notification"
                                        tooltip="Remove notification"
                                        onClick={() => removePendingDestination(index)}
                                        disabledReason={busyReason}
                                        data-attr="platform-alert-remove-pending-destination"
                                    >
                                        <IconTrash />
                                    </Button>
                                </ItemActions>
                            </Item>
                        )
                    })}
                </ItemGroup>
            )}
        </div>
    )
}
