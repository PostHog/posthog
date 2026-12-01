import './ErrorTrackingAlertEditor.scss'

import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId, useState } from 'react'

import { IconChevronDown, IconPlusSmall } from '@posthog/icons'
import {
    Button,
    Dialog,
    DialogBody,
    DialogContent,
    DialogDescription,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuTrigger,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    FieldSet,
    Input,
    Item,
    ItemContent,
    ItemDescription,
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
    ALERT_DESTINATION_DESCRIPTION,
    ALERT_EDITOR_PAGE_TITLES,
    ALERT_TRIGGER_LABELS,
    ALERT_TRIGGERS,
    AlertEditorView,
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
    const busyReason = busy ? 'Wait for the current changes to finish' : undefined
    const [page, setPage] = useState<AlertEditorView>('overview')
    const view = createdAlertId ? 'destinations' : page
    const title = createdAlertId
        ? 'Destinations'
        : view === 'overview'
          ? alert
              ? 'Edit alert'
              : 'New alert'
          : ALERT_EDITOR_PAGE_TITLES[view]
    const cooldownMinutes = alertForm.cooldownMinutes ?? 0
    const notificationProps = {
        alertId: alert?.id,
        sourceKind: ERROR_TRACKING_SOURCE,
        typeOptions: ERROR_TRACKING_DESTINATION_TYPES,
    }
    const canSubmit = view === 'overview' || !!createdAlertId
    const saveDisabledReason = busyReason ?? (alert && !alertFormChanged ? 'No changes to save' : undefined)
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
                    <DialogTitle>{title}</DialogTitle>
                    {view === 'filters' && <DialogDescription>All filters must match.</DialogDescription>}
                </DialogHeader>
                <DialogBody>
                    <Form
                        id={formId}
                        logic={errorTrackingAlertEditorLogic}
                        props={props}
                        formKey="alertForm"
                        enableFormOnSubmit={canSubmit}
                        className="flex flex-col gap-4"
                    >
                        {saveError && (
                            <Item tone="destructive" size="sm" role="alert">
                                <ItemContent>
                                    <ItemDescription>{saveError}</ItemDescription>
                                </ItemContent>
                            </Item>
                        )}
                        {view === 'overview' && (
                            <FieldSet disabled={saving} className="min-w-0 gap-4">
                                <Field data-invalid={!!errors.name}>
                                    <FieldLabel htmlFor={`${formId}-name`}>Name</FieldLabel>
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
                                <Field data-invalid={!!errors.triggers}>
                                    <FieldLabel htmlFor={`${formId}-triggers`}>Triggers</FieldLabel>
                                    <DropdownMenu modal={false}>
                                        <DropdownMenuTrigger
                                            render={
                                                <Button
                                                    id={`${formId}-triggers`}
                                                    variant="outline"
                                                    className="w-full justify-between"
                                                />
                                            }
                                        >
                                            <span>
                                                {alertForm.triggers.length
                                                    ? `${alertForm.triggers.length} selected`
                                                    : 'Select triggers'}
                                            </span>
                                            <IconChevronDown className="size-3.5 text-muted-foreground" />
                                        </DropdownMenuTrigger>
                                        <DropdownMenuContent align="start">
                                            {ALERT_TRIGGERS.map((trigger) => (
                                                <DropdownMenuCheckboxItem
                                                    key={trigger}
                                                    checked={alertForm.triggers.includes(trigger)}
                                                    closeOnClick={false}
                                                    onCheckedChange={(checked) => setTrigger(trigger, checked)}
                                                >
                                                    {ALERT_TRIGGER_LABELS[trigger]}
                                                </DropdownMenuCheckboxItem>
                                            ))}
                                        </DropdownMenuContent>
                                    </DropdownMenu>
                                    <FieldError>{errors.triggers}</FieldError>
                                </Field>
                                <Field data-invalid={!!errors.properties}>
                                    <FieldLabel htmlFor={`${formId}-filters`}>Filters</FieldLabel>
                                    <Button
                                        id={`${formId}-filters`}
                                        variant="outline"
                                        className="w-full justify-between"
                                        onClick={() => setPage('filters')}
                                    >
                                        <span>
                                            {alertForm.properties.length
                                                ? `Edit filters (${alertForm.properties.length})`
                                                : 'Add filters'}
                                        </span>
                                        <IconChevronDown className="size-3.5 -rotate-90 text-muted-foreground" />
                                    </Button>
                                    <FieldError>{errors.properties}</FieldError>
                                </Field>
                                <section
                                    aria-label="Destinations"
                                    className="space-y-2"
                                    {...(saving ? { inert: '' } : {})}
                                >
                                    <Text size="sm" weight="semibold" render={<h3 className="mb-0" />}>
                                        Destinations
                                    </Text>
                                    <PlatformAlertNotifications {...notificationProps} section="list" />
                                    <div className="flex flex-wrap items-start justify-between gap-2">
                                        <Button
                                            variant="outline"
                                            size="sm"
                                            onClick={() => setPage('destinations')}
                                            disabledReason={busyReason}
                                            data-attr="error-tracking-platform-alert-add-destination"
                                        >
                                            <IconPlusSmall />
                                            <span>Add destination</span>
                                        </Button>
                                        <Field
                                            data-invalid={!!errors.cooldownMinutes}
                                            className="ml-auto w-auto items-end"
                                        >
                                            <Button
                                                variant="default"
                                                size="sm"
                                                onClick={() => setPage('advanced')}
                                                data-attr="error-tracking-platform-alert-advanced-options"
                                            >
                                                <span>Advanced options</span>
                                                {cooldownMinutes > 0 && (
                                                    <Text size="xs" variant="muted" render={<span />}>
                                                        {`Cooldown: ${cooldownMinutes} min`}
                                                    </Text>
                                                )}
                                                <IconChevronDown className="size-3.5 -rotate-90 text-muted-foreground" />
                                            </Button>
                                            <FieldError>{errors.cooldownMinutes}</FieldError>
                                        </Field>
                                    </div>
                                </section>
                            </FieldSet>
                        )}
                        {view === 'advanced' && (
                            <Field data-invalid={!!errors.cooldownMinutes}>
                                <FieldLabel htmlFor={`${formId}-cooldown`}>Notification cooldown</FieldLabel>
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
                                                event.target.value === '' ? undefined : event.target.valueAsNumber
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
                        )}
                        {view === 'filters' && (
                            <Field data-invalid={!!errors.properties}>
                                <ErrorTrackingAlertFilters {...props} />
                                <FieldError>{errors.properties}</FieldError>
                            </Field>
                        )}
                        {view === 'destinations' && (
                            <section
                                aria-label="Destinations"
                                className="ErrorTrackingAlertEditor__destinations"
                                {...(saving ? { inert: '' } : {})}
                            >
                                <PlatformAlertNotifications
                                    {...notificationProps}
                                    description={ALERT_DESTINATION_DESCRIPTION}
                                    section={createdAlertId ? undefined : 'add'}
                                    onDestinationQueued={() => setPage('overview')}
                                />
                            </section>
                        )}
                    </Form>
                </DialogBody>
                <DialogFooter>
                    {canSubmit ? (
                        <>
                            {view === 'overview' && (
                                <Field orientation="horizontal" className="mr-auto w-auto">
                                    <Switch
                                        id={`${formId}-enabled`}
                                        checked={alertForm.enabled}
                                        onCheckedChange={(checked) => setAlertFormValue('enabled', checked)}
                                        disabledReason={busyReason}
                                    />
                                    <FieldLabel htmlFor={`${formId}-enabled`}>Enabled</FieldLabel>
                                </Field>
                            )}
                            <Button variant="outline" onClick={onClose} disabledReason={busyReason}>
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
                                {createdAlertId ? 'Retry destinations' : alert ? 'Save changes' : 'Create alert'}
                            </Button>
                        </>
                    ) : (
                        <Button variant="outline" onClick={() => setPage('overview')} disabledReason={busyReason}>
                            Back to alert
                        </Button>
                    )}
                </DialogFooter>
            </DialogContent>
        </Dialog>
    )
}
