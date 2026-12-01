import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonBanner } from '@posthog/lemon-ui'
import { Button, Item, ItemActions, ItemContent, ItemDescription, Text } from '@posthog/quill'

import { slackIntegrationLogic } from 'lib/integrations/slackIntegrationLogic'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import {
    AlertNotificationDestinationEditor,
    AlertNotificationDestinationEditorProps,
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
} from 'products/alerts/frontend/components/AlertNotificationDestinationEditor'
import { destinationMessageAction } from 'products/alerts/frontend/components/destinationMessageAction'
import { QuillAlertNotificationDestinationEditor } from 'products/alerts/frontend/components/QuillAlertNotificationDestinationEditor'
import { PlatformAlertDestinationTypeEnumApi } from 'products/alerts_platform/frontend/generated/api.schemas'

import { AlertRecipientInput } from './AlertRecipientInput'
import {
    AlertDestinationEntry,
    DESTINATION_TYPE_OPTIONS,
    DestinationDescription,
    describeDestination,
    describePendingDestination,
    isNativeRecipientDestination,
    supportsNativeRecipientDestinations,
} from './platformAlertDestinations'
import { PlatformAlertDestinationsLogicProps, platformAlertDestinationsLogic } from './platformAlertDestinationsLogic'
import { QuillAlertRecipientInput } from './QuillAlertRecipientInput'

export interface PlatformAlertNotificationsProps extends PlatformAlertDestinationsLogicProps {
    section?: AlertNotificationDestinationEditorProps<string>['section']
    onDestinationQueued?: () => void
    description?: string
    /** The destination types the product sends to, when it does not send to every type. */
    typeOptions?: typeof DESTINATION_TYPE_OPTIONS
    /** What the product adds to a saved destination's row, such as a link to edit its message. */
    destinationView?: (destination: AlertDestinationEntry) => Partial<AlertNotificationDestinationView>
    /** Offer "Customize" and "Reset to standard message" on each saved destination. Needs `api.customize` and `api.reset`. */
    messageCustomization?: boolean
}

function destinationDescriptionView(
    type: PlatformAlertDestinationTypeEnumApi,
    { title, detail }: DestinationDescription
): Pick<AlertNotificationDestinationView, 'title' | 'detail'> {
    return {
        title,
        detail:
            type === PlatformAlertDestinationTypeEnumApi.Email && detail ? (
                <span className="ph-no-capture ph-replay-block">{detail}</span>
            ) : (
                detail
            ),
    }
}

/** An alert's own notification destinations, in the editor every alert product uses. */
export function PlatformAlertNotifications({
    alertId,
    sourceKind,
    api,
    typeOptions = DESTINATION_TYPE_OPTIONS,
    description = 'Each destination gets a notification when the alert fires, resolves, errors, or breaks. PagerDuty gets an incident that opens when the alert fires and resolves when it resolves.',
    destinationView,
    messageCustomization = false,
    section,
    onDestinationQueued,
}: PlatformAlertNotificationsProps): JSX.Element {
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
        integrationsLoading,
        integrationsFailed,
        slackIntegrations,
        slackIntegration,
        selectedType,
        slackChannelValue,
        webhookUrl,
        urlInput,
        pagerDutyRoutingKey,
        pagerDutySeverity,
        pagerDutyRegion,
        emailInput,
        inAppUserIds,
        recipientError,
        addDisabledReason,
    } = useValues(logic)
    const {
        addSelectedDestination,
        removePendingDestination,
        deleteDestination,
        customizeDestination,
        resetDestinationMessage,
        setSelectedType,
        setSlackChannelValue,
        setWebhookUrl,
        setPagerDutyRoutingKey,
        setPagerDutySeverity,
        setPagerDutyRegion,
        setEmailInput,
        setInAppUserIds,
        loadIntegrations,
        loadDestinations,
        setSelectedSlackIntegrationId,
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
        ...destinationDescriptionView(
            destination.type,
            describeDestination({
                ...destination,
                slack_channel_name:
                    destination.slack_channel_name ??
                    slackChannels.find((channel) => channel.id === destination.slack_channel_id)?.name,
            })
        ),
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
        ...destinationDescriptionView(destination.type, describePendingDestination(destination)),
        onRemove: () => removePendingDestination(index),
    }))

    const nativeRecipientsSupported = supportsNativeRecipientDestinations(sourceKind, api)
    const RecipientInput = quillSurface ? QuillAlertRecipientInput : AlertRecipientInput
    let recipientInput: AlertNotificationDestinationEditorProps<PlatformAlertDestinationTypeEnumApi>['recipientInput']
    if (nativeRecipientsSupported && selectedType === PlatformAlertDestinationTypeEnumApi.Email) {
        recipientInput = (addButton) => (
            <RecipientInput
                kind="email"
                label="Email addresses"
                help="Separate addresses with commas or line breaks. Recipients can be outside your organization."
                value={emailInput}
                onChange={setEmailInput}
                error={emailInput.trim() ? recipientError : undefined}
                addButton={addButton}
            />
        )
    } else if (nativeRecipientsSupported && selectedType === PlatformAlertDestinationTypeEnumApi.InApp) {
        recipientInput = (addButton) => (
            <RecipientInput
                kind="in-app"
                label="Project members"
                help="Choose members with access to this project."
                value={inAppUserIds}
                onChange={setInAppUserIds}
                error={inAppUserIds.length ? recipientError : undefined}
                addButton={addButton}
            />
        )
    }

    const empty =
        section === 'list' && !destinationsLoading && !destinationsLoadFailed && !existing.length && !pending.length
    const editorProps: AlertNotificationDestinationEditorProps<PlatformAlertDestinationTypeEnumApi> = {
        section,
        description,
        destinations: {
            showExisting: !!alertId,
            existingLoading: destinationsLoading,
            existing,
            pending,
            pendingTooltip: alertId
                ? savingDestinations
                    ? 'Adding destination'
                    : 'Could not be added. Remove it and add it again.'
                : 'Added when you create the alert',
        },
        notificationType: {
            options: nativeRecipientsSupported
                ? typeOptions
                : typeOptions.filter(({ value }) => !isNativeRecipientDestination(value)),
            value: selectedType,
            onChange: setSelectedType,
        },
        slack: {
            notificationType: PlatformAlertDestinationTypeEnumApi.Slack,
            integrationsLoading,
            integrationsFailed,
            onRetryIntegrations: loadIntegrations,
            integrations: slackIntegrations,
            integration: slackIntegration,
            onIntegrationChange: setSelectedSlackIntegrationId,
            channelValue: slackChannelValue,
            onChannelValueChange: setSlackChannelValue,
        },
        url: urlInput ? { input: urlInput, value: webhookUrl, onChange: setWebhookUrl } : undefined,
        pagerduty:
            selectedType === PlatformAlertDestinationTypeEnumApi.Pagerduty
                ? {
                      routingKey: pagerDutyRoutingKey,
                      onRoutingKeyChange: setPagerDutyRoutingKey,
                      severity: pagerDutySeverity,
                      onSeverityChange: setPagerDutySeverity,
                      region: pagerDutyRegion,
                      onRegionChange: setPagerDutyRegion,
                  }
                : undefined,
        recipientInput,
        add: {
            onClick: () => {
                if (!addDisabledReason) {
                    addSelectedDestination()
                    onDestinationQueued?.()
                }
            },
            disabledReason: addDisabledReason,
        },
    }

    if (quillSurface) {
        return (
            <div className="flex flex-col gap-2">
                {destinationsLoadFailed ? (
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
                ) : null}
                {empty ? (
                    <Text size="sm" variant="muted" render={<p className="m-0" />}>
                        No destinations added yet.
                    </Text>
                ) : (
                    <QuillAlertNotificationDestinationEditor {...editorProps} />
                )}
            </div>
        )
    }

    return (
        <div className="space-y-2">
            {destinationsLoadFailed ? (
                <LemonBanner type="error" action={{ children: 'Retry', onClick: () => loadDestinations() }}>
                    Could not load this alert's destinations. Retry before you add or remove any.
                </LemonBanner>
            ) : null}
            {empty ? (
                <p className="text-sm text-muted m-0">No destinations added yet.</p>
            ) : (
                <AlertNotificationDestinationEditor {...editorProps} />
            )}
        </div>
    )
}
