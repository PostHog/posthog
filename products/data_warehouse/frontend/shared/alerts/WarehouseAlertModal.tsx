import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import { LemonCheckbox, LemonInput, LemonInputSelect, LemonSegmentedButton, LemonSwitch } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import {
    PlatformAlertConfigurationSourceKindEnumApi,
    WarehouseAlertGroupByEnumApi,
} from 'products/alerts_platform/frontend/generated/api.schemas'
import { SourceKindAlertModal } from 'products/alerts_platform/frontend/sourceKindAlerts/SourceKindAlertModal'
import { sourceKindAlertsLogic } from 'products/alerts_platform/frontend/sourceKindAlerts/sourceKindAlertsLogic'

import { WarehouseAlertsProps, warehouseAlertListProps } from './warehouseAlertConfig'
import { warehouseAlertModalLogic } from './warehouseAlertModalLogic'
import { WarehouseAlertNotifications } from './WarehouseAlertNotifications'
import { warehouseAlertTargetsLogic } from './warehouseAlertTargetsLogic'

export function WarehouseAlertModal(props: WarehouseAlertsProps): JSX.Element {
    const logic = warehouseAlertModalLogic(props)
    const { isOpen, editing, isAlertFormSubmitting } = useValues(logic)
    const { closeModal, submitAlertForm } = useActions(logic)
    const { targetOptions } = useValues(warehouseAlertTargetsLogic({ kind: props.kind }))
    const listProps = warehouseAlertListProps(props.kind, props.targetId)
    const { deleteAlert } = useActions(sourceKindAlertsLogic(listProps))

    const isSourceAlert = props.kind === PlatformAlertConfigurationSourceKindEnumApi.WarehouseSource
    const noun = isSourceAlert ? 'source' : 'destination'

    return (
        <SourceKindAlertModal
            isOpen={isOpen}
            editing={!!editing}
            submitting={isAlertFormSubmitting}
            description={
                isSourceAlert
                    ? 'Get notified when a source fails to sync, and again when it recovers.'
                    : 'Get notified when a destination fails to receive synced rows, and again when it recovers.'
            }
            analyticsNoun={listProps.analyticsNoun}
            onClose={closeModal}
            onSubmit={submitAlertForm}
            onDelete={() => editing && deleteAlert(editing)}
            form={
                <Form
                    logic={warehouseAlertModalLogic}
                    props={props}
                    formKey="alertForm"
                    className="flex flex-col gap-4"
                >
                    <LemonField name="name" label="Name">
                        <LemonInput data-attr="warehouse-alert-name" />
                    </LemonField>

                    <LemonField
                        name="targetIds"
                        label={isSourceAlert ? 'Sources' : 'Destinations'}
                        help={`Leave empty to watch every ${noun}, including ones you add later.`}
                    >
                        {({ value, onChange }) => (
                            <LemonInputSelect
                                mode="multiple"
                                value={value}
                                onChange={onChange}
                                placeholder={`All ${noun}s`}
                                options={targetOptions.map((option) => ({ key: option.id, label: option.label }))}
                                data-attr="warehouse-alert-targets"
                            />
                        )}
                    </LemonField>

                    {isSourceAlert ? (
                        <>
                            <LemonField
                                name="groupBy"
                                label="Send one alert"
                                help={
                                    editing
                                        ? 'Changing this closes the alerts that are firing now. They fire again on the next check if the failure continues.'
                                        : undefined
                                }
                            >
                                {({ value, onChange }) => (
                                    <LemonSegmentedButton
                                        value={value}
                                        onChange={onChange}
                                        options={[
                                            { value: WarehouseAlertGroupByEnumApi.Source, label: 'Per source' },
                                            { value: WarehouseAlertGroupByEnumApi.Schema, label: 'Per table' },
                                        ]}
                                        size="small"
                                        data-attr="warehouse-alert-group-by"
                                    />
                                )}
                            </LemonField>
                            <LemonField name="includeBillingLimits">
                                {({ value, onChange }) => (
                                    <LemonCheckbox
                                        checked={value}
                                        onChange={onChange}
                                        label="Also alert when a table stops syncing at the billing limit"
                                        data-attr="warehouse-alert-billing-limits"
                                    />
                                )}
                            </LemonField>
                        </>
                    ) : null}

                    <LemonField name="emailProjectMembers">
                        {({ value, onChange }) => (
                            <LemonCheckbox
                                checked={value}
                                onChange={onChange}
                                label="Email the project members who get data pipeline error emails"
                                data-attr="warehouse-alert-email-members"
                            />
                        )}
                    </LemonField>

                    {editing ? (
                        <LemonField name="enabled">
                            {({ value, onChange }) => (
                                <LemonSwitch
                                    checked={value}
                                    onChange={onChange}
                                    label="Alert is on"
                                    bordered
                                    data-attr="warehouse-alert-enabled"
                                />
                            )}
                        </LemonField>
                    ) : null}
                </Form>
            }
            notifications={
                <>
                    <h4 className="mb-2">Other notification destinations</h4>
                    <WarehouseAlertNotifications alertId={editing?.id} />
                </>
            }
        />
    )
}
