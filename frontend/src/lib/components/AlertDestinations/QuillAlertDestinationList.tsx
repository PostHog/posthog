import { IconExternal, IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    ItemTitle,
    Skeleton,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { quillBadgeVariant } from 'lib/lemon-ui/LemonTag/quillBadgeVariant'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import {
    AlertDestinationListProps,
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
} from './alertDestinationTypes'

function DestinationTag({
    label,
    type,
    tooltip,
}: NonNullable<AlertNotificationDestinationView['tags']>[number]): JSX.Element {
    const variant = quillBadgeVariant(type)

    if (!tooltip) {
        return <Badge variant={variant}>{label}</Badge>
    }

    return (
        <Tooltip>
            <TooltipTrigger render={<Badge variant={variant} tabIndex={0} />}>{label}</TooltipTrigger>
            <TooltipContent className="max-w-80">{tooltip}</TooltipContent>
        </Tooltip>
    )
}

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
                <Button
                    size="icon-sm"
                    nativeButton={false}
                    render={<LinkPrimitive to={action.url} target={action.targetBlank ? '_blank' : undefined} />}
                    aria-label={action.tooltip}
                    tooltip={action.tooltip}
                >
                    <IconExternal />
                </Button>
            )
        case 'button':
            return action.url && !action.disabledReason ? (
                <Button
                    variant="outline"
                    size="sm"
                    nativeButton={false}
                    render={<LinkPrimitive to={action.url} />}
                    data-attr={action.dataAttr}
                >
                    {action.label}
                </Button>
            ) : (
                <Button variant="outline" size="sm" disabledReason={action.disabledReason} data-attr={action.dataAttr}>
                    {action.label}
                </Button>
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
        return (
            <div className="flex flex-col gap-2">
                <Skeleton className="h-8" />
                <Skeleton className="h-8" />
            </div>
        )
    }

    if (destinations.length === 0) {
        return null
    }

    return (
        <div className="flex flex-col gap-2">
            {destinations.map((destination) => (
                <Item key={destination.key} variant="outline" size="sm">
                    <ItemContent className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                            <ItemTitle className="truncate">{destination.title}</ItemTitle>
                            {destination.tags?.map((tag) => (
                                <DestinationTag key={tag.label} {...tag} />
                            ))}
                        </div>
                        {destination.detail ? (
                            <ItemDescription className="truncate">{destination.detail}</ItemDescription>
                        ) : null}
                    </ItemContent>
                    <ItemActions className="flex-wrap">
                        {destination.messageAction ? (
                            <Button
                                variant="outline"
                                size="sm"
                                onClick={destination.messageAction.onClick}
                                loading={destination.messageAction.loading}
                                tooltip={destination.messageAction.tooltip}
                                data-attr={destination.messageAction.dataAttr}
                            >
                                {destination.messageAction.label}
                            </Button>
                        ) : null}
                        <DestinationViewAction action={destination.viewAction} />
                        <Button
                            variant="destructive-outline"
                            size="icon-sm"
                            onClick={destination.onDelete}
                            loading={destination.deleting}
                            disabledReason={destination.deleting ? 'Deleting notification.' : undefined}
                            aria-label="Delete notification"
                            tooltip="Delete notification"
                        >
                            <IconTrash />
                        </Button>
                    </ItemActions>
                </Item>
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
        <div className="flex flex-col gap-2">
            {destinations.map((destination) => (
                <Item key={destination.key} variant="outline" size="sm">
                    <ItemContent className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                            <ItemTitle className="truncate">{destination.title}</ItemTitle>
                            <DestinationTag label="Pending" type="warning" tooltip={tooltip} />
                        </div>
                        {destination.detail ? (
                            <ItemDescription className="truncate">{destination.detail}</ItemDescription>
                        ) : null}
                    </ItemContent>
                    <ItemActions>
                        <Button
                            variant="destructive-outline"
                            size="icon-sm"
                            onClick={destination.onRemove}
                            aria-label="Remove notification"
                            tooltip="Remove notification"
                        >
                            <IconTrash />
                        </Button>
                    </ItemActions>
                </Item>
            ))}
        </div>
    )
}

export function QuillAlertDestinationList({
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
