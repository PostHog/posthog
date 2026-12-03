import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonBanner } from '@posthog/lemon-ui'
import { Button, Item, ItemActions, ItemContent, ItemDescription } from '@posthog/quill'

import { AlertDestinationList } from 'lib/components/AlertDestinations/AlertDestinationList'
import {
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
} from 'lib/components/AlertDestinations/alertDestinationTypes'
import { destinationMessageAction } from 'lib/components/AlertDestinations/destinationMessageAction'
import { QuillAlertDestinationList } from 'lib/components/AlertDestinations/QuillAlertDestinationList'
import { slackIntegrationLogic } from 'lib/integrations/slackIntegrationLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertDestinationTypeEnumApi } from '../generated/api.schemas'
import { AlertDestinationEntry, describeDestination, describePendingDestination } from './platformAlertDestinations'
import { PlatformAlertDestinationsLogicProps, platformAlertDestinationsLogic } from './platformAlertDestinationsLogic'

export interface PlatformAlertDestinationListProps extends PlatformAlertDestinationsLogicProps {
    destinationView?: (destination: AlertDestinationEntry) => Partial<AlertNotificationDestinationView>
    messageCustomization?: boolean
}

export function PlatformAlertDestinationList({
    alertId,
    sourceKind,
    api,
    destinationView,
    messageCustomization = false,
}: PlatformAlertDestinationListProps): JSX.Element | null {
    const logic = platformAlertDestinationsLogic({ alertId, sourceKind, api })
    const quillSurface = useQuillSurface()
    const {
        destinations,
        destinationsLoading,
        destinationsLoadFailed,
        savingDestinations,
        deletingDestinationIds,
        changingMessageDestinationIds,
        pendingDestinations,
    } = useValues(logic)
    const {
        removePendingDestination,
        deleteDestination,
        customizeDestination,
        resetDestinationMessage,
        loadDestinations,
    } = useActions(logic)
    // A Slack destination saved before its channel's name was kept shows the name Slack has for it now.
    const unnamedSlackWorkspaceId = destinations.find(
        (destination) =>
            destination.type === PlatformAlertDestinationTypeEnumApi.Slack && !destination.slack_channel_name
    )?.slack_workspace_id
    const slackLogic = slackIntegrationLogic({ id: unnamedSlackWorkspaceId ?? 0 })
    const { slackChannels } = useValues(slackLogic)
    const { loadAllSlackChannels } = useActions(slackLogic)
    useEffect(() => {
        if (unnamedSlackWorkspaceId) {
            loadAllSlackChannels()
        }
    }, [unnamedSlackWorkspaceId, loadAllSlackChannels])

    const existing: AlertNotificationDestinationView[] = destinations.map((destination) => ({
        key: destination.id,
        ...describeDestination({
            ...destination,
            slack_channel_name:
                destination.slack_channel_name ??
                slackChannels.find((channel) => channel.id === destination.slack_channel_id)?.name,
        }),
        tags: destination.enabled ? undefined : [{ label: 'Paused' }],
        onDelete: () => deleteDestination(destination),
        deleting: deletingDestinationIds.has(destination.id),
        messageAction: messageCustomization
            ? destinationMessageAction({
                  messageCustomized: !!destination.message_customized,
                  loading: changingMessageDestinationIds.has(destination.id),
                  onCustomize: () => customizeDestination(destination),
                  onReset: () => resetDestinationMessage(destination),
              })
            : undefined,
        ...destinationView?.(destination),
    }))

    const pending: PendingAlertNotificationDestinationView[] = pendingDestinations.map((destination, index) => ({
        key: `${destination.type}-${index}`,
        ...describePendingDestination(destination),
        onRemove: () => removePendingDestination(index),
    }))

    if (!destinationsLoading && !destinationsLoadFailed && !existing.length && !pending.length) {
        return null
    }
    const listProps = {
        loading: destinationsLoading,
        existing,
        pending,
        pendingTooltip: alertId
            ? savingDestinations
                ? 'Adding destination'
                : 'Could not be added. Remove it and add it again.'
            : 'Added when you create the alert',
    }
    if (quillSurface) {
        return (
            <div className="flex flex-col gap-2">
                {destinationsLoadFailed && (
                    <Item tone="destructive" size="sm">
                        <ItemContent>
                            <ItemDescription>
                                Could not load this alert's destinations. Retry before you add or remove any.
                            </ItemDescription>
                        </ItemContent>
                        <ItemActions>
                            <Button variant="outline" onClick={() => loadDestinations()}>
                                Retry
                            </Button>
                        </ItemActions>
                    </Item>
                )}
                <QuillAlertDestinationList {...listProps} />
            </div>
        )
    }
    return (
        <div className="space-y-2">
            {destinationsLoadFailed && (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: () => loadDestinations() }}>
                    Could not load this alert's destinations. Retry before you add or remove any.
                </LemonBanner>
            )}
            <AlertDestinationList {...listProps} />
        </div>
    )
}
