import { useActions, useValues } from 'kea'

import {
    AlertNotificationDestinationEditor,
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
} from 'products/alerts/frontend/components/AlertNotificationDestinationEditor'

import { destinationLabel } from './billingAlertDisplay'
import {
    BillingAlertNotificationLogicProps,
    BillingAlertNotificationType,
    billingAlertNotificationLogic,
} from './billingAlertNotificationLogic'

const DESTINATION_OPTIONS = [
    { value: 'slack' as const, label: 'Slack' },
    { value: 'teams' as const, label: 'Microsoft Teams' },
    { value: 'webhook' as const, label: 'Webhook' },
]

export function BillingAlertNotifications(props: BillingAlertNotificationLogicProps): JSX.Element {
    const logic = billingAlertNotificationLogic(props)
    const {
        pendingDestinations,
        selectedType,
        integrationsLoading,
        integrationsFailed,
        slackIntegrations,
        selectedSlackIntegration,
        slackChannel,
        webhookUrl,
        addDisabledReason,
        deletingDestinationIds,
        destinations,
        destinationsLoading,
    } = useValues(logic)
    const {
        setSelectedType,
        setSelectedIntegrationId,
        setSlackChannel,
        setWebhookUrl,
        addSelectedDestination,
        removePendingDestination,
        deleteDestination,
        loadIntegrations,
    } = useActions(logic)

    const existingDestinations: AlertNotificationDestinationView[] = (destinations ?? []).map((destination) => ({
        key: destination.id,
        title: destinationLabel(destination.type),
        detail: destination.slack_channel_name
            ? `#${destination.slack_channel_name}`
            : (destination.webhook_url ?? undefined),
        tags: [{ label: 'Active', type: 'success' }],
        onDelete: () => deleteDestination(destination),
        deleting: deletingDestinationIds.has(destination.id),
    }))
    const pendingViews: PendingAlertNotificationDestinationView[] = pendingDestinations.map((destination) => ({
        key: destination.key,
        title: destination.label,
        detail: 'Save the alert to apply this notification',
        onRemove: () => removePendingDestination(destination.key),
    }))

    return (
        <div data-attr="billing-alert-notifications">
            <AlertNotificationDestinationEditor<BillingAlertNotificationType>
                description="Each destination hears when the alert fires and when it resolves."
                destinations={{
                    showExisting: props.alert !== null,
                    existingLoading: destinationsLoading,
                    existing: existingDestinations,
                    pending: pendingViews,
                }}
                notificationType={{
                    options: DESTINATION_OPTIONS,
                    value: selectedType,
                    onChange: setSelectedType,
                    dropdownPlacement: 'top-start',
                }}
                slack={{
                    notificationType: 'slack',
                    integrationsLoading,
                    integrationsFailed,
                    onRetryIntegrations: loadIntegrations,
                    integrations: slackIntegrations,
                    integration: selectedSlackIntegration,
                    onIntegrationChange: setSelectedIntegrationId,
                    channelValue: slackChannel,
                    onChannelValueChange: setSlackChannel,
                }}
                url={
                    selectedType === 'slack'
                        ? undefined
                        : {
                              input: {
                                  placeholder:
                                      selectedType === 'teams'
                                          ? 'https://<region>.logic.azure.com/...'
                                          : 'https://example.com/webhook',
                              },
                              value: webhookUrl,
                              onChange: setWebhookUrl,
                          }
                }
                add={{ onClick: addSelectedDestination, disabledReason: addDisabledReason }}
            />
        </div>
    )
}
