import { LemonBanner, LemonButton, LemonInput, LemonSelect, LemonSkeleton } from '@posthog/lemon-ui'

import {
    ALERT_PAGERDUTY_REGION_OPTIONS,
    ALERT_PAGERDUTY_SEVERITY_OPTIONS,
} from 'lib/components/AlertDestinations/alertDestinationTypes'
import { IntegrationChoice } from 'lib/components/CyclotronJob/integrations/IntegrationChoice'
import { SlackChannelPicker, SlackNotConfiguredBanner } from 'lib/integrations/SlackIntegrationHelpers'

import {
    PAGERDUTY_INTEGRATION_KEY_HELP,
    PlatformAlertDestinationFormViewProps,
} from './platformAlertDestinationFormTypes'

export function LemonPlatformAlertDestinationForm({
    typeOptions,
    selectedType,
    onTypeChange,
    field,
    onAdd,
    onAddEnter,
    addDisabledReason,
}: PlatformAlertDestinationFormViewProps): JSX.Element {
    const addButton = (
        <LemonButton
            type="primary"
            size="small"
            onClick={onAdd}
            disabledReason={addDisabledReason}
            className="shrink-0"
        >
            Add
        </LemonButton>
    )

    return (
        <div className="space-y-3 max-w-xl" data-prevent-wizard-submit>
            <LemonSelect fullWidth options={typeOptions} value={selectedType} onChange={onTypeChange} />

            {field?.kind === 'slack-loading' && <LemonSkeleton className="h-10" />}
            {field?.kind === 'slack-error' && (
                <LemonBanner type="error" action={{ children: 'Try again', onClick: field.onRetry }}>
                    Couldn't load Slack workspaces.
                </LemonBanner>
            )}
            {field?.kind === 'slack-unconnected' && (
                <SlackNotConfiguredBanner type="warning" className="max-w-4xl" onConnected={field.onConnected} />
            )}
            {field?.kind === 'slack-connected' && (
                <div className="space-y-3">
                    {field.onIntegrationChange && (
                        <fieldset className="space-y-1">
                            <legend className="text-sm font-medium">Slack workspace</legend>
                            <IntegrationChoice
                                integration="slack"
                                value={field.integration.id}
                                onChange={field.onIntegrationChange}
                                allowClear={false}
                            />
                        </fieldset>
                    )}
                    <fieldset className="space-y-1">
                        <legend className="text-sm font-medium">Channel</legend>
                        <div className="flex flex-col sm:flex-row items-start gap-2">
                            <div className="flex-1 min-w-0 w-full">
                                <SlackChannelPicker
                                    value={field.channel ?? undefined}
                                    onChange={field.onChannelChange}
                                    integration={field.integration}
                                />
                            </div>
                            {addButton}
                        </div>
                    </fieldset>
                </div>
            )}

            {field?.kind === 'url' && (
                <div className="space-y-1">
                    <div className="flex flex-col sm:flex-row items-start gap-2">
                        {/* Keep webhook secrets out of autocapture and session replay. */}
                        <LemonInput
                            className="ph-no-capture ph-replay-block"
                            placeholder={field.input.placeholder}
                            value={field.value}
                            onChange={field.onChange}
                            onPressEnter={onAddEnter}
                            fullWidth
                        />
                        {addButton}
                    </div>
                    {field.input.helpText ? <p className="text-xs text-muted-alt m-0">{field.input.helpText}</p> : null}
                </div>
            )}

            {field?.kind === 'pagerduty' && (
                <div className="space-y-3">
                    <fieldset className="space-y-1">
                        <legend className="text-sm font-medium">Integration key</legend>
                        <div className="flex flex-col sm:flex-row items-start gap-2">
                            {/* The password type does not stop autocapture from recording copied text. */}
                            <LemonInput
                                type="password"
                                autoComplete="off"
                                className="ph-no-capture"
                                placeholder="32-character Events API v2 integration key"
                                value={field.routingKey}
                                onChange={field.onRoutingKeyChange}
                                onPressEnter={onAddEnter}
                                fullWidth
                                data-attr="alert-pagerduty-routing-key"
                            />
                            {addButton}
                        </div>
                        <p className="text-xs text-muted-alt m-0">{PAGERDUTY_INTEGRATION_KEY_HELP}</p>
                    </fieldset>
                    <div className="flex flex-col sm:flex-row gap-3">
                        <fieldset className="space-y-1 flex-1 min-w-0">
                            <legend className="text-sm font-medium">Severity</legend>
                            <LemonSelect
                                fullWidth
                                options={ALERT_PAGERDUTY_SEVERITY_OPTIONS}
                                value={field.severity}
                                onChange={field.onSeverityChange}
                                data-attr="alert-pagerduty-severity"
                            />
                        </fieldset>
                        <fieldset className="space-y-1 flex-1 min-w-0">
                            <legend className="text-sm font-medium">Service region</legend>
                            <LemonSelect
                                fullWidth
                                options={ALERT_PAGERDUTY_REGION_OPTIONS}
                                value={field.region}
                                onChange={field.onRegionChange}
                                data-attr="alert-pagerduty-region"
                            />
                        </fieldset>
                    </div>
                </div>
            )}
        </div>
    )
}
