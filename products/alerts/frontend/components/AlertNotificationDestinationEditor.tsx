import { KeyboardEvent, ReactNode } from 'react'

import { LemonButton, LemonBanner, LemonInput, LemonSelect, LemonSelectOptions, LemonSkeleton } from '@posthog/lemon-ui'

import { addDestinationOnEnter } from 'lib/components/AlertDestinations/addDestinationOnEnter'
import { AlertDestinationList } from 'lib/components/AlertDestinations/AlertDestinationList'
import {
    AlertNotificationDestinationView,
    PendingAlertNotificationDestinationView,
    AlertNotificationUrlInput,
    AlertNotificationPagerDutyInput,
    ALERT_PAGERDUTY_SEVERITY_OPTIONS,
    ALERT_PAGERDUTY_REGION_OPTIONS,
} from 'lib/components/AlertDestinations/alertDestinationTypes'
import { IntegrationChoice } from 'lib/components/CyclotronJob/integrations/IntegrationChoice'
import { SlackChannelPicker, SlackNotConfiguredBanner } from 'lib/integrations/SlackIntegrationHelpers'

import { IntegrationType } from '~/types'

export interface AlertNotificationDestinationEditorProps<NotificationType extends string> {
    description?: ReactNode
    destinations: {
        showExisting: boolean
        existingLoading: boolean
        existing: AlertNotificationDestinationView[]
        pending: PendingAlertNotificationDestinationView[]
        pendingTooltip?: string
    }
    notificationType: {
        options: LemonSelectOptions<NotificationType>
        value: NotificationType
        onChange: (type: NotificationType) => void
        /** Where the type dropdown opens. Set 'top-start' when the editor sits near the bottom of the page. */
        dropdownPlacement?: 'top-start' | 'bottom-start'
    }
    slack: {
        notificationType: NotificationType
        integrationsLoading: boolean
        integrationsFailed: boolean
        onRetryIntegrations: () => void
        integrations?: IntegrationType[]
        integration?: IntegrationType
        onIntegrationChange?: (integrationId: number | null) => void
        channelValue: string | null
        onChannelValueChange: (value: string | null) => void
    }
    url?: {
        input: AlertNotificationUrlInput
        value: string
        onChange: (value: string) => void
    }
    pagerduty?: AlertNotificationPagerDutyInput
    add: {
        onClick: () => void
        disabledReason?: string
    }
}

export function AlertNotificationDestinationEditor<NotificationType extends string>({
    description,
    destinations,
    notificationType,
    slack,
    url,
    pagerduty,
    add,
}: AlertNotificationDestinationEditorProps<NotificationType>): JSX.Element {
    const addDestinationButton = (
        <LemonButton
            type="primary"
            size="small"
            onClick={add.onClick}
            disabledReason={add.disabledReason}
            className="shrink-0"
        >
            Add
        </LemonButton>
    )
    const addDestinationButtonIsInline =
        notificationType.value === slack.notificationType || Boolean(url) || Boolean(pagerduty)
    const addOnEnter = (event: KeyboardEvent<HTMLInputElement>): void => addDestinationOnEnter(event, add)

    let slackDestinationInput: JSX.Element | null = null
    if (notificationType.value === slack.notificationType) {
        if (slack.integrationsLoading || slack.integrations === undefined) {
            slackDestinationInput = <LemonSkeleton className="h-10" />
        } else if (slack.integrationsFailed) {
            slackDestinationInput = (
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Try again',
                        onClick: slack.onRetryIntegrations,
                    }}
                >
                    Couldn't load Slack workspaces.
                </LemonBanner>
            )
        } else if (slack.integration) {
            slackDestinationInput = (
                <div className="space-y-3">
                    {(slack.integrations?.length ?? 0) > 1 ? (
                        <fieldset className="space-y-1">
                            <legend className="text-sm font-medium">Slack workspace</legend>
                            <IntegrationChoice
                                integration="slack"
                                value={slack.integration.id}
                                onChange={(integrationId) => {
                                    if (integrationId !== slack.integration?.id) {
                                        slack.onIntegrationChange?.(integrationId)
                                    }
                                }}
                                allowClear={false}
                            />
                        </fieldset>
                    ) : null}
                    <fieldset className="space-y-1">
                        <legend className="text-sm font-medium">Channel</legend>
                        <div className="flex flex-col sm:flex-row items-start gap-2">
                            <div className="flex-1 min-w-0 w-full">
                                <SlackChannelPicker
                                    value={slack.channelValue ?? undefined}
                                    onChange={slack.onChannelValueChange}
                                    integration={slack.integration}
                                />
                            </div>
                            {addDestinationButton}
                        </div>
                    </fieldset>
                </div>
            )
        } else {
            slackDestinationInput = (
                <SlackNotConfiguredBanner
                    type="warning"
                    className="max-w-4xl"
                    onConnected={slack.onIntegrationChange}
                />
            )
        }
    }

    const hasDestinations =
        (destinations.showExisting && (destinations.existingLoading || destinations.existing.length > 0)) ||
        destinations.pending.length > 0

    return (
        <div className="flex flex-col gap-4" data-prevent-wizard-submit>
            {description ? <p className="text-xs text-muted-alt m-0">{description}</p> : null}

            <AlertDestinationList
                loading={destinations.showExisting && destinations.existingLoading}
                existing={destinations.showExisting ? destinations.existing : []}
                pending={destinations.pending}
                pendingTooltip={destinations.pendingTooltip}
            />

            {hasDestinations ? <hr className="border-border m-0" /> : null}

            <div className="space-y-3 max-w-xl">
                <LemonSelect
                    fullWidth
                    dropdownPlacement={notificationType.dropdownPlacement}
                    options={notificationType.options}
                    value={notificationType.value}
                    onChange={notificationType.onChange}
                />

                {slackDestinationInput}

                {url ? (
                    <div className="space-y-1">
                        <div className="flex flex-col sm:flex-row items-start gap-2">
                            {/* The URL's path carries its secret. Autocapture records copied text, and session
                                replay records what is typed, so the input is kept out of both. */}
                            <LemonInput
                                className="ph-no-capture ph-replay-block"
                                placeholder={url.input.placeholder}
                                value={url.value}
                                onChange={url.onChange}
                                onPressEnter={addOnEnter}
                                fullWidth
                            />
                            {addDestinationButton}
                        </div>
                        {url.input.helpText ? <p className="text-xs text-muted-alt m-0">{url.input.helpText}</p> : null}
                    </div>
                ) : null}

                {pagerduty ? (
                    <div className="space-y-3">
                        <fieldset className="space-y-1">
                            <legend className="text-sm font-medium">Integration key</legend>
                            <div className="flex flex-col sm:flex-row items-start gap-2">
                                {/* Autocapture records copied text, which the password type does not stop. */}
                                <LemonInput
                                    type="password"
                                    autoComplete="off"
                                    className="ph-no-capture"
                                    placeholder="32-character Events API v2 integration key"
                                    value={pagerduty.routingKey}
                                    onChange={pagerduty.onRoutingKeyChange}
                                    onPressEnter={addOnEnter}
                                    fullWidth
                                    data-attr="alert-pagerduty-routing-key"
                                />
                                {addDestinationButton}
                            </div>
                            <p className="text-xs text-muted-alt m-0">
                                In PagerDuty, add an "Events API v2" integration to the service you want to page and
                                paste its integration key here. An incident opens when the alert starts firing and
                                resolves when it stops.
                            </p>
                        </fieldset>
                        <div className="flex flex-col sm:flex-row gap-3">
                            <fieldset className="space-y-1 flex-1 min-w-0">
                                <legend className="text-sm font-medium">Severity</legend>
                                <LemonSelect
                                    fullWidth
                                    options={ALERT_PAGERDUTY_SEVERITY_OPTIONS}
                                    value={pagerduty.severity}
                                    onChange={pagerduty.onSeverityChange}
                                    data-attr="alert-pagerduty-severity"
                                />
                            </fieldset>
                            <fieldset className="space-y-1 flex-1 min-w-0">
                                <legend className="text-sm font-medium">Service region</legend>
                                <LemonSelect
                                    fullWidth
                                    options={ALERT_PAGERDUTY_REGION_OPTIONS}
                                    value={pagerduty.region}
                                    onChange={pagerduty.onRegionChange}
                                    data-attr="alert-pagerduty-region"
                                />
                            </fieldset>
                        </div>
                    </div>
                ) : null}

                {!addDestinationButtonIsInline ? addDestinationButton : null}
            </div>
        </div>
    )
}
