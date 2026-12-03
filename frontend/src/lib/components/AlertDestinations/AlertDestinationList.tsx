import { IconExternal, IconTrash } from '@posthog/icons'
import { LemonButton, LemonSkeleton, LemonTag, Tooltip } from '@posthog/lemon-ui'

import {
    AlertDestinationListProps,
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
} from './alertDestinationTypes'

function DestinationViewAction({
    action,
}: {
    action: AlertNotificationDestinationView['viewAction']
}): JSX.Element | null {
    if (!action) {
        return null
    }

    switch (action.kind) {
        case 'icon':
            return (
                <LemonButton
                    icon={<IconExternal />}
                    size="xsmall"
                    to={action.url}
                    targetBlank={action.targetBlank}
                    hideExternalLinkIcon
                    tooltip={action.tooltip}
                />
            )
        case 'button':
            return (
                <LemonButton
                    size="xsmall"
                    type="secondary"
                    to={action.url}
                    disabledReason={action.disabledReason}
                    data-attr={action.dataAttr}
                >
                    {action.label}
                </LemonButton>
            )
        default: {
            const exhaustiveCheck: never = action
            return exhaustiveCheck
        }
    }
}

function ExistingDestinations({
    loading,
    destinations,
}: {
    loading: boolean
    destinations: AlertNotificationDestinationView[]
}): JSX.Element | null {
    if (loading) {
        return <LemonSkeleton className="h-8" repeat={2} />
    }

    if (destinations.length === 0) {
        return null
    }

    return (
        <div className="space-y-2">
            {destinations.map((destination) => (
                <div key={destination.key} className="flex items-center justify-between border rounded p-2 gap-2">
                    <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                            <span className="text-sm font-medium truncate">{destination.title}</span>
                            {destination.tags?.map((tag) => (
                                <Tooltip key={tag.label} title={tag.tooltip}>
                                    <LemonTag type={tag.type} size="small">
                                        {tag.label}
                                    </LemonTag>
                                </Tooltip>
                            ))}
                        </div>
                        {destination.detail ? (
                            <span className="text-xs text-muted-alt truncate block">{destination.detail}</span>
                        ) : null}
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                        {destination.messageAction ? (
                            <LemonButton
                                size="xsmall"
                                type="secondary"
                                onClick={destination.messageAction.onClick}
                                loading={destination.messageAction.loading}
                                tooltip={destination.messageAction.tooltip}
                                data-attr={destination.messageAction.dataAttr}
                            >
                                {destination.messageAction.label}
                            </LemonButton>
                        ) : null}
                        <DestinationViewAction action={destination.viewAction} />
                        <LemonButton
                            icon={<IconTrash />}
                            size="xsmall"
                            status="danger"
                            onClick={destination.onDelete}
                            loading={destination.deleting}
                            disabledReason={destination.deleting ? 'Deleting notification.' : undefined}
                            tooltip="Delete notification"
                        />
                    </div>
                </div>
            ))}
        </div>
    )
}

function PendingDestinations({
    destinations,
    tooltip = 'Save this alert to add this destination.',
}: {
    destinations: PendingAlertNotificationDestinationView[]
    tooltip?: string
}): JSX.Element | null {
    if (destinations.length === 0) {
        return null
    }

    return (
        <div className="space-y-2">
            {destinations.map((destination) => (
                <div key={destination.key} className="flex items-center justify-between border rounded p-2 gap-2">
                    <div className="flex-1 min-w-0">
                        <div className="flex items-center gap-2 flex-wrap">
                            <span className="text-sm font-medium truncate">{destination.title}</span>
                            <Tooltip title={tooltip}>
                                <LemonTag type="warning" size="small">
                                    Pending
                                </LemonTag>
                            </Tooltip>
                        </div>
                        {destination.detail ? (
                            <span className="text-xs text-muted-alt truncate block">{destination.detail}</span>
                        ) : null}
                    </div>
                    <LemonButton
                        icon={<IconTrash />}
                        size="xsmall"
                        status="danger"
                        onClick={destination.onRemove}
                        tooltip="Remove notification"
                    />
                </div>
            ))}
        </div>
    )
}

export function AlertDestinationList({
    loading,
    existing,
    pending,
    pendingTooltip,
}: AlertDestinationListProps): JSX.Element {
    return (
        <>
            <ExistingDestinations loading={loading} destinations={existing} />
            <PendingDestinations destinations={pending} tooltip={pendingTooltip} />
        </>
    )
}
