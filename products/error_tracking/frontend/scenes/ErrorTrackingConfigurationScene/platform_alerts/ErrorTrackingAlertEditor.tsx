import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'
import { useId } from 'react'

import {
    LemonBanner,
    LemonButton,
    LemonCheckbox,
    LemonDivider,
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
    ALERT_TRIGGERS,
    ALERT_DESTINATION_DESCRIPTION,
    ALERT_TRIGGER_LABELS,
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
    const { setTrigger } = useActions(logic)
    const { pendingDestinations, savingDestinations, deletingDestinationIds } = useValues(
        platformAlertDestinationsLogic({ alertId: alert?.id, sourceKind: ERROR_TRACKING_SOURCE })
    )
    const formId = useId()
    const busy = saving || savingDestinations || deletingDestinationIds.size > 0
    const saveLabel = createdAlertId ? 'Retry destinations' : alert ? 'Save changes' : 'Create alert'
    const saveDisabledReason = busy
        ? 'Wait for the current changes to finish'
        : alert && !alertFormChanged
          ? 'No changes to save'
          : undefined

    return (
        <LemonModal
            isOpen
            title={alert ? 'Edit alert' : 'New alert'}
            width={660}
            onClose={onClose}
            closable={!busy}
            hasUnsavedInput={alertFormChanged || pendingDestinations.length > 0}
            footer={
                <>
                    <LemonButton
                        type="secondary"
                        onClick={onClose}
                        disabledReason={busy ? 'Wait for the current changes to finish' : undefined}
                    >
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
                        {saveLabel}
                    </LemonButton>
                </>
            }
        >
            <Form
                id={formId}
                logic={errorTrackingAlertEditorLogic}
                props={props}
                formKey="alertForm"
                enableFormOnSubmit
                className="space-y-4"
            >
                {saveError && <LemonBanner type="error">{saveError}</LemonBanner>}

                {!createdAlertId && (
                    <fieldset disabled={saving} className="space-y-4 border-0 p-0 m-0 min-w-0">
                        <LemonField name="name" label="Name">
                            <LemonInput
                                maxLength={MAX_ALERT_NAME_LENGTH}
                                data-attr="error-tracking-platform-alert-name"
                            />
                        </LemonField>
                        <LemonField name="triggers" label="Notify when">
                            {() => (
                                <div role="group" aria-label="Notify when" className="flex flex-wrap gap-x-4 gap-y-2">
                                    {ALERT_TRIGGERS.map((trigger) => (
                                        <LemonCheckbox
                                            key={trigger}
                                            label={ALERT_TRIGGER_LABELS[trigger]}
                                            checked={alertForm.triggers.includes(trigger)}
                                            onChange={(checked) => setTrigger(trigger, checked)}
                                        />
                                    ))}
                                </div>
                            )}
                        </LemonField>
                        <LemonField
                            name="properties"
                            label="Event filters"
                            help="All filters must match the exception event."
                        >
                            {() => <ErrorTrackingAlertFilters {...props} />}
                        </LemonField>
                        <LemonField
                            name="cooldownMinutes"
                            label="Notification cooldown (minutes)"
                            help="Minimum time between notifications for the same issue. Set to 0 for no cooldown."
                        >
                            <LemonInput type="number" min={0} max={MAX_ALERT_COOLDOWN} step={1} />
                        </LemonField>
                        <LemonField name="enabled">
                            {({ value, onChange }) => (
                                <LemonSwitch checked={value} onChange={onChange} label="Enabled" />
                            )}
                        </LemonField>
                    </fieldset>
                )}

                <LemonDivider />
                <section aria-label="Destinations" {...(saving ? { inert: '' } : {})}>
                    <h4>Destinations</h4>
                    <PlatformAlertNotifications
                        alertId={alert?.id}
                        sourceKind={ERROR_TRACKING_SOURCE}
                        typeOptions={ERROR_TRACKING_DESTINATION_TYPES}
                        description={ALERT_DESTINATION_DESCRIPTION}
                    />
                </section>
            </Form>
        </LemonModal>
    )
}
