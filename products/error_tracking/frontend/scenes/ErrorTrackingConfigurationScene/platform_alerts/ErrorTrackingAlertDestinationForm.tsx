import { useActions, useValues } from 'kea'
import { useId } from 'react'

import { LemonBanner, LemonButton, LemonInput, LemonSelect, LemonSkeleton } from '@posthog/lemon-ui'

import { SlackChannelPicker, SlackNotConfiguredBanner } from 'lib/integrations/SlackIntegrationHelpers'
import { LemonField } from 'lib/lemon-ui/LemonField'

import { PlatformAlertDestinationTypeEnumApi } from 'products/alerts_platform/frontend/generated/api.schemas'

import { destinationUrlInput, ERROR_TRACKING_DESTINATION_TYPES } from './errorTrackingAlertDestinations'
import {
    errorTrackingAlertDestinationsLogic,
    type ErrorTrackingAlertDestinationsLogicProps,
} from './errorTrackingAlertDestinationsLogic'
import { ErrorTrackingAlertRecipientSelect } from './ErrorTrackingAlertRecipientSelect'

export function ErrorTrackingAlertDestinationForm({
    onDestinationQueued,
    ...props
}: ErrorTrackingAlertDestinationsLogicProps & { onDestinationQueued: () => void }): JSX.Element {
    const logic = errorTrackingAlertDestinationsLogic(props)
    const {
        destinationType,
        slackChannel,
        slackIntegration,
        integrations,
        integrationsLoading,
        integrationsLoadFailed,
        destinationUrl,
        urlError,
        addDisabledReason,
        savingDestinations,
        recipients,
        recipientError,
    } = useValues(logic)
    const {
        setDestinationType,
        setSlackIntegrationId,
        setSlackChannel,
        setDestinationUrl,
        loadIntegrations,
        addDestination,
        setEmailRecipients,
        setInAppRecipients,
    } = useActions(logic)
    const urlId = useId()
    const urlInput = destinationUrlInput(destinationType)
    const visibleUrlError = destinationUrl.trim() ? urlError : undefined
    const savingReason = savingDestinations ? 'Adding destination' : undefined
    const workspaceOptions =
        integrations
            ?.filter(({ kind }) => kind === 'slack')
            .map(({ id, display_name }) => ({ value: id, label: display_name })) ?? []

    const addButton = (
        <LemonButton
            type="primary"
            htmlType="button"
            onClick={() => addDestination(onDestinationQueued)}
            loading={savingDestinations}
            disabledReason={savingReason ?? addDisabledReason}
            data-attr="error-tracking-platform-alert-queue-destination"
            className="shrink-0"
        >
            Add
        </LemonButton>
    )

    let slackFields: JSX.Element | undefined
    if (destinationType === PlatformAlertDestinationTypeEnumApi.Slack) {
        if (integrationsLoading || (!integrations && !integrationsLoadFailed)) {
            slackFields = <LemonSkeleton className="h-10" />
        } else if (integrationsLoadFailed) {
            slackFields = (
                <LemonBanner type="error" action={{ children: 'Try again', onClick: () => loadIntegrations() }}>
                    Couldn't load Slack workspaces.
                </LemonBanner>
            )
        } else if (!slackIntegration) {
            slackFields = <SlackNotConfiguredBanner type="warning" onConnected={setSlackIntegrationId} />
        } else {
            slackFields = (
                <>
                    {workspaceOptions.length > 1 && (
                        <fieldset className="min-w-0 space-y-1">
                            <legend className="text-sm font-medium">Slack workspace</legend>
                            <LemonSelect
                                fullWidth
                                aria-label="Slack workspace"
                                options={workspaceOptions}
                                value={slackIntegration.id}
                                onChange={setSlackIntegrationId}
                                disabledReason={savingReason}
                            />
                        </fieldset>
                    )}
                    <fieldset className="min-w-0 space-y-1">
                        <legend className="text-sm font-medium">Channel</legend>
                        <div className="flex flex-wrap items-start gap-2">
                            <div className="min-w-0 flex-1 basis-52">
                                <SlackChannelPicker
                                    integration={slackIntegration}
                                    value={slackChannel ?? undefined}
                                    onChange={setSlackChannel}
                                    disabled={savingDestinations}
                                />
                            </div>
                            {addButton}
                        </div>
                    </fieldset>
                </>
            )
        }
    }

    return (
        <div className="flex max-w-xl flex-col gap-3">
            <LemonSelect
                fullWidth
                aria-label="Notification type"
                options={ERROR_TRACKING_DESTINATION_TYPES}
                value={destinationType}
                onChange={setDestinationType}
                disabledReason={savingReason}
            />
            {(destinationType === 'email' || destinationType === 'in_app') && (
                <LemonField.Pure
                    label={destinationType === 'email' ? 'Email recipients' : 'In-app recipients'}
                    help="Choose project members or organization roles. Role membership is checked when notifications are sent."
                    error={recipients.userIds.length + recipients.roleIds.length > 20 ? recipientError : undefined}
                >
                    <div className="flex flex-wrap items-start gap-2">
                        <div className="min-w-0 flex-1 basis-52">
                            <ErrorTrackingAlertRecipientSelect
                                value={recipients}
                                onChange={destinationType === 'email' ? setEmailRecipients : setInAppRecipients}
                            />
                        </div>
                        {addButton}
                    </div>
                </LemonField.Pure>
            )}
            {slackFields}
            {urlInput && (
                <LemonField.Pure
                    label="Destination URL"
                    htmlFor={urlId}
                    help={urlInput.helpText}
                    error={visibleUrlError}
                    className="gap-1"
                >
                    <div className="flex flex-wrap items-start gap-2">
                        <LemonInput
                            id={urlId}
                            className="ph-no-capture ph-replay-block min-w-0 flex-1 basis-52"
                            autoComplete="off"
                            spellCheck={false}
                            placeholder={urlInput.placeholder}
                            value={destinationUrl}
                            onChange={setDestinationUrl}
                            onKeyDown={(event) => {
                                if (event.key !== 'Enter') {
                                    return
                                }
                                event.stopPropagation()
                                if (event.nativeEvent.isComposing) {
                                    return
                                }
                                event.preventDefault()
                                if (!savingDestinations && !addDisabledReason) {
                                    addDestination(onDestinationQueued)
                                }
                            }}
                            disabledReason={savingReason}
                            status={visibleUrlError ? 'danger' : 'default'}
                        />
                        {addButton}
                    </div>
                </LemonField.Pure>
            )}
        </div>
    )
}
