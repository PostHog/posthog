import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId, useState } from 'react'

import {
    Button,
    Checkbox,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    FieldLegend,
    FieldSet,
    Input,
    Item,
    ItemContent,
    ItemDescription,
    Separator,
    Switch,
    Text,
} from '@posthog/quill'

import { closesIntoLemonPopover } from 'lib/components/QuillSurface/closesIntoLemonPopover'

import { platformAlertDestinationsLogic } from 'products/alerts_platform/frontend/destinations/platformAlertDestinationsLogic'
import { PlatformAlertNotifications } from 'products/alerts_platform/frontend/destinations/PlatformAlertNotifications'

import { ErrorTrackingAlertEditorProps } from './ErrorTrackingAlertEditor'
import { errorTrackingAlertEditorLogic } from './errorTrackingAlertEditorLogic'
import { ErrorTrackingAlertFilters } from './ErrorTrackingAlertFilters'
import {
    ALERT_TRIGGERS,
    ALERT_DESTINATION_DESCRIPTION,
    ALERT_TRIGGER_LABELS,
    ERROR_TRACKING_DESTINATION_TYPES,
    ERROR_TRACKING_SOURCE,
    MAX_ALERT_COOLDOWN,
    MAX_ALERT_NAME_LENGTH,
} from './errorTrackingAlertForm'

export function QuillErrorTrackingAlertEditor({ onClose, ...props }: ErrorTrackingAlertEditorProps): JSX.Element {
    const { alert } = props
    const logic = errorTrackingAlertEditorLogic(props)
    const { alertForm, alertFormAllErrors, showAlertFormErrors, alertFormChanged, saving, createdAlertId, saveError } =
        useValues(logic)
    const { setAlertFormValue, setTrigger } = useActions(logic)
    const { pendingDestinations, savingDestinations, deletingDestinationIds } = useValues(
        platformAlertDestinationsLogic({ alertId: alert?.id, sourceKind: ERROR_TRACKING_SOURCE })
    )
    const formId = useId()
    const busy = saving || savingDestinations || deletingDestinationIds.size > 0
    const [advancedOpen, setAdvancedOpen] = useState(alertForm.cooldownMinutes !== 0 || !alertForm.enabled)
    const saveLabel = createdAlertId ? 'Retry destinations' : alert ? 'Save changes' : 'Create alert'
    const saveDisabledReason = busy
        ? 'Wait for the current changes to finish'
        : alert && !alertFormChanged
          ? 'No changes to save'
          : undefined
    const errors = showAlertFormErrors ? alertFormAllErrors : {}

    return (
        <Dialog
            open
            modal={false}
            onOpenChange={(open, details) => {
                if (
                    busy ||
                    closesIntoLemonPopover(open, details) ||
                    (details.reason === 'outside-press' && (alertFormChanged || pendingDestinations.length > 0))
                ) {
                    details.cancel()
                } else if (!open) {
                    onClose()
                }
            }}
        >
            <DialogContent size="wide" className="max-w-160" showCloseButton={!busy}>
                <DialogHeader>
                    <DialogTitle>{alert ? 'Edit alert' : 'New alert'}</DialogTitle>
                    <DialogDescription>Choose which issue changes send notifications.</DialogDescription>
                </DialogHeader>
                <DialogBody>
                    <Form
                        id={formId}
                        logic={errorTrackingAlertEditorLogic}
                        props={props}
                        formKey="alertForm"
                        enableFormOnSubmit
                        className="flex flex-col gap-4"
                    >
                        {saveError && (
                            <Item tone="destructive" size="sm" role="alert">
                                <ItemContent>
                                    <ItemDescription>{saveError}</ItemDescription>
                                </ItemContent>
                            </Item>
                        )}
                        {!createdAlertId && (
                            <FieldSet disabled={saving} className="min-w-0 gap-4">
                                <Field data-invalid={!!errors.name}>
                                    <FieldLabel htmlFor={`${formId}-name`}>Alert name</FieldLabel>
                                    <Input
                                        id={`${formId}-name`}
                                        value={alertForm.name}
                                        maxLength={MAX_ALERT_NAME_LENGTH}
                                        placeholder="e.g. Production issue changes"
                                        onChange={(event) => setAlertFormValue('name', event.target.value)}
                                        aria-invalid={!!errors.name}
                                        data-attr="error-tracking-platform-alert-name"
                                    />
                                    <FieldError>{errors.name}</FieldError>
                                </Field>
                                <FieldSet className="gap-2">
                                    <FieldLegend variant="label">Notify when</FieldLegend>
                                    <FieldDescription>Notify for any selected issue change.</FieldDescription>
                                    <div className="flex flex-wrap gap-x-4 gap-y-2">
                                        {ALERT_TRIGGERS.map((trigger) => (
                                            <FieldLabel key={trigger} className="font-normal">
                                                <Checkbox
                                                    checked={alertForm.triggers.includes(trigger)}
                                                    onCheckedChange={(checked) => setTrigger(trigger, checked)}
                                                />
                                                {ALERT_TRIGGER_LABELS[trigger]}
                                            </FieldLabel>
                                        ))}
                                    </div>
                                    <FieldError>{errors.triggers}</FieldError>
                                </FieldSet>
                                <Field>
                                    <Text weight="semibold" size="sm">
                                        Filters (optional)
                                    </Text>
                                    <FieldDescription>All filters must match the exception event.</FieldDescription>
                                    <ErrorTrackingAlertFilters {...props} />
                                    <FieldError>{errors.properties}</FieldError>
                                </Field>
                            </FieldSet>
                        )}

                        <Separator />
                        <section className="space-y-2" aria-label="Destinations" {...(saving ? { inert: '' } : {})}>
                            <Text size="sm" weight="semibold" render={<h4 />}>
                                Notifications
                            </Text>
                            <PlatformAlertNotifications
                                alertId={alert?.id}
                                sourceKind={ERROR_TRACKING_SOURCE}
                                typeOptions={ERROR_TRACKING_DESTINATION_TYPES}
                                description={ALERT_DESTINATION_DESCRIPTION}
                            />
                        </section>
                        {!createdAlertId && (
                            <FieldSet disabled={saving} className="min-w-0">
                                <Collapsible
                                    open={advancedOpen || !!errors.cooldownMinutes}
                                    onOpenChange={setAdvancedOpen}
                                >
                                    <CollapsibleTrigger className="w-full justify-between">
                                        <span>Advanced options</span>
                                        <Text size="xs" variant="muted" render={<span />}>
                                            {`${alertForm.cooldownMinutes ?? 0} min cooldown · ${alertForm.enabled ? 'Enabled' : 'Disabled'}`}
                                        </Text>
                                    </CollapsibleTrigger>
                                    <CollapsibleContent className="pt-3 space-y-4">
                                        <Field data-invalid={!!errors.cooldownMinutes}>
                                            <FieldLabel htmlFor={`${formId}-cooldown`}>
                                                Notification cooldown
                                            </FieldLabel>
                                            <div className="flex items-center gap-2">
                                                <Input
                                                    id={`${formId}-cooldown`}
                                                    type="number"
                                                    min={0}
                                                    max={MAX_ALERT_COOLDOWN}
                                                    step={1}
                                                    className="w-24"
                                                    value={alertForm.cooldownMinutes ?? ''}
                                                    onChange={(event) =>
                                                        setAlertFormValue(
                                                            'cooldownMinutes',
                                                            event.target.value === ''
                                                                ? undefined
                                                                : event.target.valueAsNumber
                                                        )
                                                    }
                                                    aria-invalid={!!errors.cooldownMinutes}
                                                />
                                                <Text size="sm" variant="muted">
                                                    minutes
                                                </Text>
                                            </div>
                                            <FieldDescription>
                                                Wait between notifications for the same issue. Set to 0 for no cooldown.
                                            </FieldDescription>
                                            <FieldError>{errors.cooldownMinutes}</FieldError>
                                        </Field>
                                        <Field orientation="horizontal" className="justify-between">
                                            <FieldLabel htmlFor={`${formId}-enabled`}>Alert enabled</FieldLabel>
                                            <Switch
                                                id={`${formId}-enabled`}
                                                checked={alertForm.enabled}
                                                onCheckedChange={(checked) => setAlertFormValue('enabled', checked)}
                                            />
                                        </Field>
                                    </CollapsibleContent>
                                </Collapsible>
                            </FieldSet>
                        )}
                    </Form>
                </DialogBody>
                <DialogFooter>
                    <Button
                        variant="outline"
                        onClick={onClose}
                        disabledReason={busy ? 'Wait for the current changes to finish' : undefined}
                    >
                        {createdAlertId ? 'Close' : 'Cancel'}
                    </Button>
                    <Button
                        variant="primary"
                        type="submit"
                        form={formId}
                        loading={saving}
                        disabledReason={saveDisabledReason}
                        data-attr="error-tracking-platform-alert-save"
                    >
                        {saveLabel}
                    </Button>
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
