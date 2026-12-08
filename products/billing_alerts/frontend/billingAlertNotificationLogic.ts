import { MakeLogicType, actions, afterMount, connect, kea, key, listeners, path, props, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'

import { lemonToast } from '@posthog/lemon-ui'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { billingLogic } from 'lib/logic/billing/billingLogic'
import { isHttpsUrl } from 'lib/utils/url'
import { teamLogic } from 'scenes/teamLogic'

import type { IntegrationType, OrganizationType } from '~/types'

import { billingAlertsDestinationsList, billingAlertsPartialUpdate } from 'products/billing/frontend/generated/api'
import type {
    BillingAlertConfigurationApi,
    BillingAlertDestinationApi,
    BillingAlertDestinationCreateDataApi,
} from 'products/billing/frontend/generated/api.schemas'

import { billingAlertsLogic } from './billingAlertsLogic'
import { billingAlertRequestError } from './billingAlertUtils'

export type BillingAlertNotificationType = 'slack' | 'teams' | 'webhook'

export interface PendingBillingAlertDestination {
    key: string
    label: string
    payload: BillingAlertDestinationCreateDataApi
}

export interface BillingAlertNotificationLogicProps {
    alert: BillingAlertConfigurationApi | null
}

export interface billingAlertNotificationLogicValues {
    currentOrganization: OrganizationType | null
    currentTeamId: number | null
    integrations: IntegrationType[] | null
    integrationsLoading: boolean
    integrationsFailed: boolean
    slackIntegrations: IntegrationType[]
    selectedSlackIntegration: IntegrationType | undefined
    pendingDestinations: PendingBillingAlertDestination[]
    selectedType: BillingAlertNotificationType
    selectedIntegrationId: number | null
    slackChannel: string | null
    webhookUrl: string
    addDisabledReason: string | undefined
    homeTeamMismatch: boolean
    deletingDestinationIds: Set<string>
    destinations: BillingAlertDestinationApi[] | null
    destinationsLoading: boolean
}

export interface billingAlertNotificationLogicActions {
    setSelectedType: (selectedType: BillingAlertNotificationType) => { selectedType: BillingAlertNotificationType }
    setSelectedIntegrationId: (integrationId: number | null) => { integrationId: number | null }
    setSlackChannel: (slackChannel: string | null) => { slackChannel: string | null }
    setWebhookUrl: (webhookUrl: string) => { webhookUrl: string }
    addSelectedDestination: () => { value: true }
    addPendingDestination: (destination: PendingBillingAlertDestination) => {
        destination: PendingBillingAlertDestination
    }
    removePendingDestination: (key: string) => { key: string }
    clearCreatedDestinations: (keys: string[]) => { keys: string[] }
    setDestinationDeleting: (id: string, deleting: boolean) => { id: string; deleting: boolean }
    deleteDestination: (destination: BillingAlertDestinationApi) => {
        destination: BillingAlertDestinationApi
    }
    loadDestinations: () => void
    loadDestinationsSuccess: (destinations: BillingAlertDestinationApi[] | null) => {
        destinations: BillingAlertDestinationApi[] | null
    }
    loadDestinationsFailure: (error: string, errorObject?: unknown) => { error: string; errorObject?: unknown }
    loadAlerts: () => void
    alertUpdated: (alert: BillingAlertConfigurationApi) => { alert: BillingAlertConfigurationApi }
    loadIntegrations: () => void
    loadIntegrationsFailure: (error: string) => { error: string }
    loadIntegrationsSuccess: (integrations: IntegrationType[] | null) => {
        integrations: IntegrationType[] | null
    }
}

export type billingAlertNotificationLogicType = MakeLogicType<
    billingAlertNotificationLogicValues,
    billingAlertNotificationLogicActions,
    BillingAlertNotificationLogicProps
>

export const billingAlertNotificationLogic = kea<billingAlertNotificationLogicType>([
    path(['products', 'billingAlerts', 'frontend', 'billingAlertNotificationLogic']),
    props({} as BillingAlertNotificationLogicProps),
    key(({ alert }) => alert?.id ?? 'new'),
    connect({
        values: [
            billingLogic,
            ['currentOrganization'],
            teamLogic,
            ['currentTeamId'],
            integrationsLogic,
            ['integrations', 'integrationsLoading'],
        ],
        actions: [
            billingAlertsLogic,
            ['loadAlerts', 'alertUpdated'],
            integrationsLogic,
            ['loadIntegrations', 'loadIntegrationsFailure', 'loadIntegrationsSuccess'],
        ],
    }),
    actions({
        setSelectedType: (selectedType: BillingAlertNotificationType) => ({ selectedType }),
        setSelectedIntegrationId: (integrationId: number | null) => ({ integrationId }),
        setSlackChannel: (slackChannel: string | null) => ({ slackChannel }),
        setWebhookUrl: (webhookUrl: string) => ({ webhookUrl }),
        addSelectedDestination: true,
        addPendingDestination: (destination: PendingBillingAlertDestination) => ({ destination }),
        removePendingDestination: (key: string) => ({ key }),
        clearCreatedDestinations: (keys: string[]) => ({ keys }),
        deleteDestination: (destination: BillingAlertDestinationApi) => ({ destination }),
        setDestinationDeleting: (id: string, deleting: boolean) => ({ id, deleting }),
    }),
    reducers({
        pendingDestinations: [
            [] as PendingBillingAlertDestination[],
            {
                addPendingDestination: (state, { destination }) => [...state, destination],
                removePendingDestination: (state, { key }) => state.filter((destination) => destination.key !== key),
                clearCreatedDestinations: (state, { keys }) =>
                    state.filter((destination) => !keys.includes(destination.key)),
            },
        ],
        selectedType: [
            'slack' as BillingAlertNotificationType,
            { setSelectedType: (_, { selectedType }) => selectedType },
        ],
        integrationsFailed: [
            false,
            {
                loadIntegrations: () => false,
                loadIntegrationsFailure: () => true,
                loadIntegrationsSuccess: () => false,
            },
        ],
        // null means "no explicit choice": selectedSlackIntegration falls back to the first workspace.
        selectedIntegrationId: [
            null as number | null,
            {
                setSelectedIntegrationId: (_, { integrationId }) => integrationId,
            },
        ],
        slackChannel: [
            null as string | null,
            {
                setSlackChannel: (_, { slackChannel }) => slackChannel,
                setSelectedIntegrationId: () => null,
            },
        ],
        webhookUrl: [
            '',
            {
                setWebhookUrl: (_, { webhookUrl }) => webhookUrl,
            },
        ],
        deletingDestinationIds: [
            new Set<string>(),
            {
                setDestinationDeleting: (state, { id, deleting }) =>
                    deleting ? new Set([...state, id]) : new Set([...state].filter((candidate) => candidate !== id)),
            },
        ],
    }),
    loaders(({ props, values }) => ({
        destinations: [
            null as BillingAlertDestinationApi[] | null,
            {
                loadDestinations: async (_, breakpoint) => {
                    const organizationId = values.currentOrganization?.id
                    if (!organizationId || !props.alert) {
                        return []
                    }
                    await breakpoint()
                    const destinations = await billingAlertsDestinationsList(organizationId, props.alert.id)
                    await breakpoint()
                    return destinations
                },
            },
        ],
    })),
    selectors({
        slackIntegrations: [
            (selectors) => [selectors.integrations],
            (integrations: IntegrationType[] | null): IntegrationType[] =>
                integrations?.filter((integration) => integration.kind === 'slack') ?? [],
        ],
        selectedSlackIntegration: [
            (selectors) => [selectors.slackIntegrations, selectors.selectedIntegrationId],
            (integrations: IntegrationType[], integrationId: number | null): IntegrationType | undefined =>
                integrations.find((integration) => integration.id === integrationId) ?? integrations[0],
        ],
        homeTeamMismatch: [
            (selectors) => [(_, props) => props.alert, selectors.currentTeamId],
            (alert: BillingAlertConfigurationApi | null, currentTeamId: number | null): boolean =>
                Boolean(alert && currentTeamId && alert.home_team_id !== currentTeamId),
        ],
        addDisabledReason: [
            (selectors) => [
                selectors.selectedType,
                selectors.selectedSlackIntegration,
                selectors.slackChannel,
                selectors.webhookUrl,
                selectors.pendingDestinations,
                selectors.destinations,
                selectors.homeTeamMismatch,
            ],
            (
                selectedType: BillingAlertNotificationType,
                integration: IntegrationType | undefined,
                slackChannel: string | null,
                webhookUrl: string,
                pending: PendingBillingAlertDestination[],
                destinations: BillingAlertDestinationApi[] | null,
                homeTeamMismatch: boolean
            ): string | undefined => {
                if (destinations?.some((destination) => destination.type === selectedType)) {
                    return 'This alert already has that destination type.'
                }
                if (pending.some((destination) => destination.payload.type === selectedType)) {
                    return 'That destination is already pending.'
                }
                if (selectedType === 'slack') {
                    if (homeTeamMismatch) {
                        return "Switch to this alert's project to use its Slack integrations."
                    }
                    if (!integration) {
                        return 'Connect Slack first.'
                    }
                    return slackChannel ? undefined : 'Select a Slack channel.'
                }
                return isHttpsUrl(webhookUrl) ? undefined : 'Enter a valid HTTPS webhook URL.'
            },
        ],
    }),
    listeners(({ actions, values, props }) => ({
        addSelectedDestination: () => {
            if (values.addDisabledReason) {
                return
            }
            let pending: PendingBillingAlertDestination
            if (values.selectedType === 'slack' && values.selectedSlackIntegration && values.slackChannel) {
                const [channelId, channelLabel] = values.slackChannel.split('|')
                pending = {
                    key: `slack-${values.selectedSlackIntegration.id}-${channelId}`,
                    label: `Slack: ${channelLabel || channelId}`,
                    payload: {
                        type: 'slack',
                        slack_workspace_id: values.selectedSlackIntegration.id,
                        slack_channel_id: channelId,
                        slack_channel_name: channelLabel?.replace(/^#/, '') || channelId,
                    },
                }
                actions.setSlackChannel(null)
            } else {
                const url = values.webhookUrl.trim()
                pending = {
                    key: `${values.selectedType}-${url}`,
                    label: `${values.selectedType === 'teams' ? 'Microsoft Teams' : 'Webhook'}: ${url}`,
                    payload: { type: values.selectedType, webhook_url: url },
                }
                actions.setWebhookUrl('')
            }
            actions.addPendingDestination(pending)
        },
        deleteDestination: async ({ destination }) => {
            const organizationId = values.currentOrganization?.id
            if (!organizationId || !props.alert || values.deletingDestinationIds.has(destination.id)) {
                return
            }
            actions.setDestinationDeleting(destination.id, true)
            try {
                const alert = await billingAlertsPartialUpdate(organizationId, props.alert.id, {
                    destination_changes: { delete: [destination.id] },
                })
                // The org may have switched while the request was in flight; don't leak the
                // success toast or a refetch into the new tenant's view.
                if (values.currentOrganization?.id !== organizationId) {
                    return
                }
                lemonToast.success('Destination removed.')
                actions.alertUpdated(alert)
                actions.loadDestinations()
                actions.loadAlerts()
            } catch (error) {
                if (values.currentOrganization?.id === organizationId) {
                    lemonToast.error(billingAlertRequestError(error))
                }
            } finally {
                actions.setDestinationDeleting(destination.id, false)
            }
        },
        loadDestinationsFailure: ({ error, errorObject }) => {
            lemonToast.error(billingAlertRequestError(errorObject ?? error))
        },
    })),
    afterMount(({ actions, props }) => {
        if (props.alert) {
            actions.loadDestinations()
        }
    }),
])
