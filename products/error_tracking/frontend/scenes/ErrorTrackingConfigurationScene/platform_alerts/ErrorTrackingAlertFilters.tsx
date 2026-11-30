import { useActions, useValues } from 'kea'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { FilterLogicalOperator } from '~/types'

import { ErrorTrackingAlertEditorLogicProps, errorTrackingAlertEditorLogic } from './errorTrackingAlertEditorLogic'
import { UNSUPPORTED_FILTER_KEYS } from './errorTrackingAlertForm'

export function ErrorTrackingAlertFilters(props: ErrorTrackingAlertEditorLogicProps): JSX.Element {
    const logic = errorTrackingAlertEditorLogic(props)
    const { alertForm } = useValues(logic)
    const { setAlertFormValue } = useActions(logic)

    return (
        <PropertyFilters
            propertyFilters={alertForm.properties}
            onChange={(properties) => setAlertFormValue('properties', properties)}
            pageKey={`error-tracking-platform-alert-${logic.key}`}
            taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
            excludedProperties={{ [TaxonomicFilterGroupType.EventProperties]: UNSUPPORTED_FILTER_KEYS }}
            eventNames={['$exception']}
            propertyGroupType={FilterLogicalOperator.And}
            hasRowOperator={false}
            sendAllKeyUpdates
            disablePopover
            buttonSize="small"
        />
    )
}
