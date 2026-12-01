import './ErrorTrackingAlertEditor.scss'

import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId, useState } from 'react'

import { IconChevronDown, IconPlusSmall } from '@posthog/icons'
import {
    LemonBanner,
    LemonButton,
    LemonCheckbox,
    LemonDropdown,
    LemonInput,
    LemonModal,
    LemonSwitch,
} from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import { platformAlertDestinationsLogic } from 'products/alerts_platform/frontend/destinations/platformAlertDestinationsLogic'
import { PlatformAlertNotifications } from 'products/alerts_platform/frontend/destinations/PlatformAlertNotifications'

import { ErrorTrackingAlertEditorLogicProps, errorTrackingAlertEditorLogic } from './errorTrackingAlertEditorLogic'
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

export interface ErrorTrackingAlertEditorProps extends ErrorTrackingAlertEditorLogicProps {
    onClose: () => void
}

export function ErrorTrackingAlertEditor({ onClose, ...props }: ErrorTrackingAlertEditorProps): JSX.Element {
    const { alert } = props
    const logic = errorTrackingAlertEditorLogic(props)
    const { alertForm, alertFormChanged, saving, createdAlertId, saveError } = useValues(logic)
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

    return (
        <LemonModal
            isOpen
            title={title}
            width={640}
            onClose={onClose}
            closable={!busy}
            hasUnsavedInput={alertFormChanged || pendingDestinations.length > 0}
            footer={
                canSubmit ? (
                    <>
                        {view === 'overview' && (
                            <LemonSwitch
                                className="mr-auto"
                                label="Enabled"
                                checked={alertForm.enabled}
                                onChange={(checked) => setAlertFormValue('enabled', checked)}
                                disabledReason={busyReason}
                            />
                        )}
                        <LemonButton type="secondary" onClick={onClose} disabledReason={busyReason}>
                            {createdAlertId ? 'Close' : 'Cancel'}
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            htmlType="submit"
                            form={formId}
                            loading={saving}
                            disabledReason={saveDisabledReason}
                            data-attr="error-tracking-platform-alert-save"
                        >
                            {createdAlertId ? 'Retry destinations' : alert ? 'Save changes' : 'Create alert'}
                        </LemonButton>
                    </>
                ) : (
                    <LemonButton type="secondary" onClick={() => setPage('overview')} disabledReason={busyReason}>
                        Back to alert
                    </LemonButton>
                )
            }
        >
            <Form
                id={formId}
                logic={errorTrackingAlertEditorLogic}
                props={props}
                formKey="alertForm"
                enableFormOnSubmit={canSubmit}
                className="flex flex-col gap-4"
            >
                {saveError && <LemonBanner type="error">{saveError}</LemonBanner>}
                {view === 'overview' && (
                    <fieldset disabled={saving} className="flex flex-col gap-4 border-0 p-0 m-0 min-w-0">
                        <LemonField name="name" label="Name">
                            <LemonInput
                                maxLength={MAX_ALERT_NAME_LENGTH}
                                placeholder="e.g. Production issue changes"
                                data-attr="error-tracking-platform-alert-name"
                            />
                        </LemonField>
                        <LemonField name="triggers" label="Triggers" htmlFor={`${formId}-triggers`}>
                            {() => (
                                <LemonDropdown
                                    matchWidth
                                    closeOnClickInside={false}
                                    overlay={
                                        <div role="group" aria-label="Triggers" className="flex flex-col gap-2 p-2">
                                            {ALERT_TRIGGERS.map((trigger) => (
                                                <LemonCheckbox
                                                    key={trigger}
                                                    label={ALERT_TRIGGER_LABELS[trigger]}
                                                    checked={alertForm.triggers.includes(trigger)}
                                                    onChange={(checked) => setTrigger(trigger, checked)}
                                                />
                                            ))}
                                        </div>
                                    }
                                >
                                    <LemonButton
                                        id={`${formId}-triggers`}
                                        type="secondary"
                                        fullWidth
                                        sideIcon={<IconChevronDown />}
                                    >
                                        {alertForm.triggers.length
                                            ? `${alertForm.triggers.length} selected`
                                            : 'Select triggers'}
                                    </LemonButton>
                                </LemonDropdown>
                            )}
                        </LemonField>
                        <LemonField name="properties" label="Filters">
                            {() => (
                                <LemonButton
                                    type="secondary"
                                    fullWidth
                                    sideIcon={<IconChevronDown className="-rotate-90" />}
                                    onClick={() => setPage('filters')}
                                >
                                    {alertForm.properties.length
                                        ? `Edit filters (${alertForm.properties.length})`
                                        : 'Add filters'}
                                </LemonButton>
                            )}
                        </LemonField>
                        <section aria-label="Destinations" className="space-y-2" {...(saving ? { inert: '' } : {})}>
                            <h3 className="text-sm font-semibold mb-0">Destinations</h3>
                            <PlatformAlertNotifications {...notificationProps} section="list" />
                            <div className="flex flex-wrap items-start justify-between gap-2">
                                <LemonButton
                                    type="secondary"
                                    size="small"
                                    icon={<IconPlusSmall />}
                                    onClick={() => setPage('destinations')}
                                    disabledReason={busyReason}
                                    data-attr="error-tracking-platform-alert-add-destination"
                                >
                                    Add destination
                                </LemonButton>
                                <LemonField name="cooldownMinutes" className="ml-auto items-end gap-1">
                                    {() => (
                                        <LemonButton
                                            type="tertiary"
                                            size="small"
                                            sideIcon={<IconChevronDown className="-rotate-90" />}
                                            onClick={() => setPage('advanced')}
                                            data-attr="error-tracking-platform-alert-advanced-options"
                                        >
                                            <span className="flex items-center gap-2">
                                                <span>Advanced options</span>
                                                {cooldownMinutes > 0 && (
                                                    <span className="text-xs font-normal text-muted">
                                                        {`Cooldown: ${cooldownMinutes} min`}
                                                    </span>
                                                )}
                                            </span>
                                        </LemonButton>
                                    )}
                                </LemonField>
                            </div>
                        </section>
                    </fieldset>
                )}
                {view === 'advanced' && (
                    <LemonField
                        name="cooldownMinutes"
                        label="Notification cooldown"
                        help="Wait between notifications for the same issue. Set to 0 for no cooldown."
                    >
                        <LemonInput
                            type="number"
                            min={0}
                            max={MAX_ALERT_COOLDOWN}
                            step={1}
                            className="w-40"
                            suffix={<span className="text-muted text-sm">minutes</span>}
                        />
                    </LemonField>
                )}
                {view === 'filters' && (
                    <LemonField name="properties" help="All filters must match.">
                        {() => <ErrorTrackingAlertFilters {...props} />}
                    </LemonField>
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
        </LemonModal>
    )
}
