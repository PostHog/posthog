import { useActions, useValues } from 'kea'

import { IconTrash } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTag } from '@posthog/lemon-ui'

import { describeDestination } from './errorTrackingAlertDestinations'
import {
    errorTrackingAlertDestinationsLogic,
    type ErrorTrackingAlertDestinationsLogicProps,
} from './errorTrackingAlertDestinationsLogic'

export function ErrorTrackingAlertDestinationList(props: ErrorTrackingAlertDestinationsLogicProps): JSX.Element | null {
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
        return <LemonSkeleton className="h-8" repeat={2} />
    }

    if (loadFailed) {
        return (
            <LemonBanner type="error" action={{ children: 'Try again', onClick: () => loadDestinations() }}>
                <span role="alert">Couldn't load this alert's destinations.</span>
            </LemonBanner>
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
                <LemonBanner key={index} type="error">
                    <span role="alert">{error}</span>
                </LemonBanner>
            ))}
            {props.alertId &&
                alertId &&
                pendingDestinations.length > 0 &&
                (destinationErrors.length > 0 || savingDestinations) && (
                    <LemonButton
                        type="secondary"
                        htmlType="button"
                        className="self-start"
                        loading={savingDestinations}
                        disabledReason={busyReason}
                        onClick={() => createPendingDestinations(alertId)}
                        data-attr="error-tracking-platform-alert-retry-destinations"
                    >
                        Retry destinations
                    </LemonButton>
                )}
            {hasDestinations && (
                <ul role="list" className="m-0 flex list-none flex-col gap-2 p-0">
                    {destinations?.map((destination) => {
                        const { title, detail } = describeDestination(destination)
                        const deleting = deletingDestinationIds.has(destination.id)
                        return (
                            <li
                                key={destination.id}
                                className="flex items-center justify-between gap-2 rounded border p-2"
                            >
                                <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span className="truncate text-sm font-medium">{title}</span>
                                        {!destination.enabled && <LemonTag size="small">Paused</LemonTag>}
                                    </div>
                                    {detail && <span className="block truncate text-xs text-muted-alt">{detail}</span>}
                                </div>
                                <LemonButton
                                    icon={<IconTrash />}
                                    size="xsmall"
                                    status="danger"
                                    tooltip="Delete notification"
                                    onClick={() => deleteDestination(destination)}
                                    loading={deleting}
                                    disabledReason={deleting ? 'Deleting notification' : busyReason}
                                    data-attr="platform-alert-delete-destination"
                                />
                            </li>
                        )
                    })}
                    {pendingDestinations.map((destination, index) => {
                        const { title, detail } = describeDestination(destination)
                        return (
                            <li
                                key={`${destination.type}-${index}`}
                                className="flex items-center justify-between gap-2 rounded border p-2"
                            >
                                <div className="min-w-0 flex-1">
                                    <div className="flex flex-wrap items-center gap-2">
                                        <span className="truncate text-sm font-medium">{title}</span>
                                        <LemonTag type="warning" size="small">
                                            Pending
                                        </LemonTag>
                                    </div>
                                    {detail && <span className="block truncate text-xs text-muted-alt">{detail}</span>}
                                </div>
                                <LemonButton
                                    icon={<IconTrash />}
                                    size="xsmall"
                                    status="danger"
                                    tooltip="Remove notification"
                                    onClick={() => removePendingDestination(index)}
                                    disabledReason={busyReason}
                                    data-attr="platform-alert-remove-pending-destination"
                                />
                            </li>
                        )
                    })}
                </ul>
            )}
        </div>
    )
}
