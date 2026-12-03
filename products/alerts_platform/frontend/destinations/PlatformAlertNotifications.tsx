import { useValues } from 'kea'

import { Separator, Text } from '@posthog/quill'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertDestinationForm } from './PlatformAlertDestinationForm'
import { PlatformAlertDestinationList, PlatformAlertDestinationListProps } from './PlatformAlertDestinationList'
import { DESTINATION_TYPE_OPTIONS } from './platformAlertDestinations'
import { platformAlertDestinationsLogic } from './platformAlertDestinationsLogic'

export interface PlatformAlertNotificationsProps extends PlatformAlertDestinationListProps {
    description?: string
    typeOptions?: typeof DESTINATION_TYPE_OPTIONS
}

export function PlatformAlertNotifications({
    description = 'Each destination gets a notification when the alert fires, resolves, errors, or breaks. PagerDuty gets an incident that opens when the alert fires and resolves when it resolves.',
    typeOptions,
    ...props
}: PlatformAlertNotificationsProps): JSX.Element {
    const quill = useQuillSurface()
    const { destinations, pendingDestinations } = useValues(
        platformAlertDestinationsLogic({ alertId: props.alertId, sourceKind: props.sourceKind, api: props.api })
    )
    const hasDestinations = destinations.length > 0 || pendingDestinations.length > 0
    return (
        <div className="flex flex-col gap-4">
            {quill ? (
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {description}
                </Text>
            ) : (
                <p className="text-xs text-muted-alt m-0">{description}</p>
            )}
            <PlatformAlertDestinationList {...props} />
            {hasDestinations && (quill ? <Separator /> : <hr className="border-border m-0" />)}
            <PlatformAlertDestinationForm
                alertId={props.alertId}
                sourceKind={props.sourceKind}
                api={props.api}
                typeOptions={typeOptions}
            />
        </div>
    )
}
