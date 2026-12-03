import { useActions, useValues } from 'kea'
import type { KeyboardEvent } from 'react'

import { addDestinationOnEnter } from 'lib/components/AlertDestinations/addDestinationOnEnter'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { PlatformAlertDestinationTypeEnumApi } from '../generated/api.schemas'
import { LemonPlatformAlertDestinationForm } from './LemonPlatformAlertDestinationForm'
import type {
    PlatformAlertDestinationField,
    PlatformAlertDestinationFormViewProps,
} from './platformAlertDestinationFormTypes'
import { DESTINATION_TYPE_OPTIONS } from './platformAlertDestinations'
import { PlatformAlertDestinationsLogicProps, platformAlertDestinationsLogic } from './platformAlertDestinationsLogic'
import { QuillPlatformAlertDestinationForm } from './QuillPlatformAlertDestinationForm'

export interface PlatformAlertDestinationFormProps extends PlatformAlertDestinationsLogicProps {
    typeOptions?: typeof DESTINATION_TYPE_OPTIONS
    /** Called once the destination is queued locally, without waiting for the save request. */
    onDestinationQueued?: () => void
}

export function PlatformAlertDestinationForm({
    alertId,
    sourceKind,
    api,
    typeOptions = DESTINATION_TYPE_OPTIONS,
    onDestinationQueued,
}: PlatformAlertDestinationFormProps): JSX.Element {
    const logic = platformAlertDestinationsLogic({ alertId, sourceKind, api })
    const quillSurface = useQuillSurface()
    const {
        selectedType,
        integrationsLoading,
        integrationsFailed,
        slackIntegrations,
        slackIntegration,
        slackChannelValue,
        urlInput,
        webhookUrl,
        pagerDutyRoutingKey,
        pagerDutySeverity,
        pagerDutyRegion,
        addDisabledReason,
    } = useValues(logic)
    const {
        setSelectedType,
        loadIntegrations,
        setSelectedSlackIntegrationId,
        setSlackChannelValue,
        setWebhookUrl,
        setPagerDutyRoutingKey,
        setPagerDutySeverity,
        setPagerDutyRegion,
        addSelectedDestination,
    } = useActions(logic)

    const allowedType = typeOptions.find(({ value }) => value === selectedType)?.value
    let field: PlatformAlertDestinationField | undefined
    if (allowedType === PlatformAlertDestinationTypeEnumApi.Slack) {
        if (integrationsLoading) {
            field = { kind: 'slack-loading' }
        } else if (integrationsFailed) {
            field = { kind: 'slack-error', onRetry: loadIntegrations }
        } else if (slackIntegrations === undefined) {
            field = { kind: 'slack-loading' }
        } else if (!slackIntegration) {
            field = { kind: 'slack-unconnected', onConnected: setSelectedSlackIntegrationId }
        } else {
            field = {
                kind: 'slack-connected',
                integration: slackIntegration,
                onIntegrationChange:
                    slackIntegrations.length > 1
                        ? (id) => {
                              if (id !== slackIntegration.id) {
                                  setSelectedSlackIntegrationId(id)
                              }
                          }
                        : undefined,
                channel: slackChannelValue,
                onChannelChange: setSlackChannelValue,
            }
        }
    } else if (allowedType === PlatformAlertDestinationTypeEnumApi.Pagerduty) {
        field = {
            kind: 'pagerduty',
            routingKey: pagerDutyRoutingKey,
            onRoutingKeyChange: setPagerDutyRoutingKey,
            severity: pagerDutySeverity,
            onSeverityChange: setPagerDutySeverity,
            region: pagerDutyRegion,
            onRegionChange: setPagerDutyRegion,
        }
    } else if (allowedType && urlInput) {
        field = { kind: 'url', input: urlInput, value: webhookUrl, onChange: setWebhookUrl }
    }

    const onAdd = (): void => {
        // A previous click or Enter can invalidate this draft before React rerenders the button.
        const current = logic.values
        if (current.addDisabledReason || !typeOptions.some(({ value }) => value === current.selectedType)) {
            return
        }
        const queuedBefore = current.pendingDestinations.length
        addSelectedDestination()
        if (logic.values.pendingDestinations.length > queuedBefore) {
            onDestinationQueued?.()
        }
    }
    const onAddEnter = (event: KeyboardEvent<HTMLInputElement>): void => {
        if (event.key === 'Enter') {
            addDestinationOnEnter(event, { onClick: onAdd, disabledReason: logic.values.addDisabledReason })
        }
    }

    const viewProps: PlatformAlertDestinationFormViewProps = {
        typeOptions,
        selectedType: allowedType,
        onTypeChange: setSelectedType,
        field,
        onAdd,
        onAddEnter,
        addDisabledReason,
    }
    return quillSurface ? (
        <QuillPlatformAlertDestinationForm {...viewProps} />
    ) : (
        <LemonPlatformAlertDestinationForm {...viewProps} />
    )
}
