import { useActions, useValues } from 'kea'
import { useId } from 'react'

import {
    Button,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    FieldLegend,
    FieldSet,
    Input,
    Item,
    ItemActions,
    ItemContent,
    ItemDescription,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Skeleton,
} from '@posthog/quill'

import { SlackChannelPicker, SlackNotConfiguredBanner } from 'lib/integrations/SlackIntegrationHelpers'

import { PlatformAlertDestinationTypeEnumApi } from 'products/alerts_platform/frontend/generated/api.schemas'

import { destinationUrlInput, ERROR_TRACKING_DESTINATION_TYPES } from './errorTrackingAlertDestinations'
import {
    errorTrackingAlertDestinationsLogic,
    type ErrorTrackingAlertDestinationsLogicProps,
} from './errorTrackingAlertDestinationsLogic'
import { ErrorTrackingAlertRecipientSelect } from './ErrorTrackingAlertRecipientSelect'

export function QuillErrorTrackingAlertDestinationForm({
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
        <Button
            variant="primary"
            type="button"
            onClick={() => addDestination(onDestinationQueued)}
            loading={savingDestinations}
            disabledReason={savingReason ?? addDisabledReason}
            data-attr="error-tracking-platform-alert-queue-destination"
            className="shrink-0"
        >
            Add
        </Button>
    )

    let slackFields: JSX.Element | undefined
    if (destinationType === PlatformAlertDestinationTypeEnumApi.Slack) {
        if (integrationsLoading || (!integrations && !integrationsLoadFailed)) {
            slackFields = <Skeleton className="h-10" />
        } else if (integrationsLoadFailed) {
            slackFields = (
                <Item tone="destructive" size="sm" role="alert">
                    <ItemContent>
                        <ItemDescription>Couldn't load Slack workspaces.</ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <Button variant="outline" type="button" onClick={() => loadIntegrations()}>
                            Try again
                        </Button>
                    </ItemActions>
                </Item>
            )
        } else if (!slackIntegration) {
            slackFields = <SlackNotConfiguredBanner type="warning" onConnected={setSlackIntegrationId} />
        } else {
            slackFields = (
                <>
                    {workspaceOptions.length > 1 && (
                        <Field>
                            <FieldLabel htmlFor={`${urlId}-workspace`}>Slack workspace</FieldLabel>
                            <Select<number>
                                items={workspaceOptions}
                                value={slackIntegration.id}
                                onValueChange={(id) => id !== null && setSlackIntegrationId(id)}
                            >
                                <SelectTrigger
                                    className="w-full"
                                    id={`${urlId}-workspace`}
                                    disabledReason={savingReason}
                                >
                                    <SelectValue />
                                </SelectTrigger>
                                <SelectContent>
                                    {workspaceOptions.map(({ value, label }) => (
                                        <SelectItem key={value} value={value}>
                                            {label}
                                        </SelectItem>
                                    ))}
                                </SelectContent>
                            </Select>
                        </Field>
                    )}
                    <FieldSet className="min-w-0 gap-1">
                        <FieldLegend variant="label">Channel</FieldLegend>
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
                    </FieldSet>
                </>
            )
        }
    }

    return (
        <div className="flex max-w-xl flex-col gap-3">
            <Field>
                <Select<PlatformAlertDestinationTypeEnumApi>
                    items={ERROR_TRACKING_DESTINATION_TYPES}
                    value={destinationType}
                    onValueChange={(type) => type !== null && setDestinationType(type)}
                >
                    <SelectTrigger className="w-full" aria-label="Notification type" disabledReason={savingReason}>
                        <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                        {ERROR_TRACKING_DESTINATION_TYPES.map(({ value, label }) => (
                            <SelectItem key={value} value={value}>
                                {label}
                            </SelectItem>
                        ))}
                    </SelectContent>
                </Select>
            </Field>
            {(destinationType === 'email' || destinationType === 'in_app') && (
                <FieldSet className="gap-1">
                    <FieldLegend variant="label">
                        {destinationType === 'email' ? 'Email recipients' : 'In-app recipients'}
                    </FieldLegend>
                    <Field>
                        <div className="flex flex-wrap items-start gap-2">
                            <div className="min-w-0 flex-1 basis-52">
                                <ErrorTrackingAlertRecipientSelect
                                    value={recipients}
                                    onChange={destinationType === 'email' ? setEmailRecipients : setInAppRecipients}
                                />
                            </div>
                            {addButton}
                        </div>
                        <FieldDescription>
                            Choose project members or organization roles. Role membership is checked when notifications
                            are sent.
                        </FieldDescription>
                        <FieldError>
                            {recipients.userIds.length + recipients.roleIds.length > 20 ? recipientError : undefined}
                        </FieldError>
                    </Field>
                </FieldSet>
            )}
            {slackFields}
            {urlInput && (
                <Field data-invalid={!!visibleUrlError}>
                    <FieldLabel htmlFor={urlId}>Destination URL</FieldLabel>
                    <div className="flex flex-wrap items-start gap-2">
                        <Input
                            id={urlId}
                            className="ph-no-capture ph-replay-block min-w-0 flex-1 basis-52"
                            autoComplete="off"
                            spellCheck={false}
                            placeholder={urlInput.placeholder}
                            value={destinationUrl}
                            onChange={(event) => setDestinationUrl(event.target.value)}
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
                            aria-invalid={!!visibleUrlError}
                            disabledReason={savingReason}
                            size="sm"
                        />
                        {addButton}
                    </div>
                    {urlInput.helpText && <FieldDescription>{urlInput.helpText}</FieldDescription>}
                    <FieldError>{visibleUrlError}</FieldError>
                </Field>
            )}
        </div>
    )
}
