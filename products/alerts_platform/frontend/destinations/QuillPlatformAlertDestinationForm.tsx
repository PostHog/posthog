import type { ComponentProps } from 'react'

import {
    Button,
    Field,
    FieldDescription,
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

function renderSelect<T extends string>(
    items: { value: T; label: string | JSX.Element }[],
    value: T | undefined,
    onChange: (value: T) => void,
    triggerProps: Pick<ComponentProps<typeof SelectTrigger>, 'id' | 'aria-label'> & { 'data-attr'?: string }
): JSX.Element {
    return (
        <Select items={items} value={value ?? null} onValueChange={(next) => next && onChange(next)}>
            <SelectTrigger className="w-full" {...triggerProps}>
                <SelectValue />
            </SelectTrigger>
            <SelectContent>
                {items.map((item) => (
                    <SelectItem key={item.value} value={item.value}>
                        {item.label}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}

export function QuillPlatformAlertDestinationForm({
    typeOptions,
    selectedType,
    onTypeChange,
    field,
    onAdd,
    onAddEnter,
    addDisabledReason,
}: PlatformAlertDestinationFormViewProps): JSX.Element {
    const addButton = (
        <Button variant="primary" onClick={onAdd} disabledReason={addDisabledReason} className="shrink-0">
            Add
        </Button>
    )

    return (
        <div className="flex max-w-xl flex-col gap-3" data-prevent-wizard-submit>
            {renderSelect(typeOptions, selectedType, onTypeChange, { 'aria-label': 'Notification type' })}

            {field?.kind === 'slack-loading' && <Skeleton className="h-10" />}
            {field?.kind === 'slack-error' && (
                <Item tone="destructive" size="sm">
                    <ItemContent>
                        <ItemDescription>Couldn't load Slack workspaces.</ItemDescription>
                    </ItemContent>
                    <ItemActions>
                        <Button variant="outline" onClick={field.onRetry}>
                            Try again
                        </Button>
                    </ItemActions>
                </Item>
            )}
            {field?.kind === 'slack-unconnected' && (
                <SlackNotConfiguredBanner type="warning" className="max-w-4xl" onConnected={field.onConnected} />
            )}
            {field?.kind === 'slack-connected' && (
                <div className="flex flex-col gap-3">
                    {field.onIntegrationChange && (
                        <FieldSet className="gap-1">
                            <FieldLegend variant="label">Slack workspace</FieldLegend>
                            <IntegrationChoice
                                integration="slack"
                                value={field.integration.id}
                                onChange={field.onIntegrationChange}
                                allowClear={false}
                            />
                        </FieldSet>
                    )}
                    <FieldSet className="gap-1">
                        <FieldLegend variant="label">Channel</FieldLegend>
                        <div className="flex flex-col items-start gap-2 sm:flex-row">
                            <div className="w-full min-w-0 flex-1">
                                <SlackChannelPicker
                                    value={field.channel ?? undefined}
                                    onChange={field.onChannelChange}
                                    integration={field.integration}
                                />
                            </div>
                            {addButton}
                        </div>
                    </FieldSet>
                </div>
            )}

            {field?.kind === 'url' && (
                <Field>
                    <div className="flex flex-col items-start gap-2 sm:flex-row">
                        {/* Keep webhook secrets out of autocapture and session replay. */}
                        <Input
                            className="ph-no-capture ph-replay-block"
                            aria-label="Destination URL"
                            placeholder={field.input.placeholder}
                            value={field.value}
                            onChange={(event) => field.onChange(event.target.value)}
                            onKeyDown={onAddEnter}
                        />
                        {addButton}
                    </div>
                    {field.input.helpText ? <FieldDescription>{field.input.helpText}</FieldDescription> : null}
                </Field>
            )}

            {field?.kind === 'pagerduty' && (
                <div className="flex flex-col gap-3">
                    <Field>
                        <FieldLabel htmlFor="alert-pagerduty-routing-key">Integration key</FieldLabel>
                        <div className="flex flex-col items-start gap-2 sm:flex-row">
                            {/* The password type does not stop autocapture from recording copied text. */}
                            <Input
                                id="alert-pagerduty-routing-key"
                                type="password"
                                autoComplete="off"
                                className="ph-no-capture"
                                placeholder="32-character Events API v2 integration key"
                                value={field.routingKey}
                                onChange={(event) => field.onRoutingKeyChange(event.target.value)}
                                onKeyDown={onAddEnter}
                                data-attr="alert-pagerduty-routing-key"
                            />
                            {addButton}
                        </div>
                        <FieldDescription>{PAGERDUTY_INTEGRATION_KEY_HELP}</FieldDescription>
                    </Field>
                    <div className="flex flex-col gap-3 sm:flex-row">
                        <Field className="min-w-0 flex-1">
                            <FieldLabel htmlFor="alert-pagerduty-severity">Severity</FieldLabel>
                            {renderSelect(ALERT_PAGERDUTY_SEVERITY_OPTIONS, field.severity, field.onSeverityChange, {
                                id: 'alert-pagerduty-severity',
                                'data-attr': 'alert-pagerduty-severity',
                            })}
                        </Field>
                        <Field className="min-w-0 flex-1">
                            <FieldLabel htmlFor="alert-pagerduty-region">Service region</FieldLabel>
                            {renderSelect(ALERT_PAGERDUTY_REGION_OPTIONS, field.region, field.onRegionChange, {
                                id: 'alert-pagerduty-region',
                                'data-attr': 'alert-pagerduty-region',
                            })}
                        </Field>
                    </div>
                </div>
            )}
        </div>
    )
}
