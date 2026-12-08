import { useActions, useValues } from 'kea'

import { PropertyFilters } from 'lib/components/PropertyFilters/PropertyFilters'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'

import { FilterLogicalOperator, PropertyFilterType } from '~/types'

import { ISSUE_SEVERITY_OPTIONS } from '../../../components/IssueSeverityTag'
import { ErrorTrackingAlertEditorLogicProps, errorTrackingAlertEditorLogic } from './errorTrackingAlertEditorLogic'
import { ISSUE_FILTER_KEYS, UNSUPPORTED_FILTER_KEYS } from './errorTrackingAlertForm'

export function ErrorTrackingAlertFilters(props: ErrorTrackingAlertEditorLogicProps): JSX.Element {
    const logic = errorTrackingAlertEditorLogic(props)
    const { alertForm } = useValues(logic)
    const { setAlertFormValue } = useActions(logic)

    const issueFilters = alertForm.properties.filter(({ type }) => type === PropertyFilterType.ErrorTrackingIssue)
    const exceptionFilters = alertForm.properties.filter(({ type }) => type !== PropertyFilterType.ErrorTrackingIssue)

    return (
        <div className="space-y-4">
            <section aria-label="Issue filters" className="flex flex-col gap-3">
                <h3 className="text-sm font-semibold mb-0">Issue filters</h3>
                <PropertyFilters
                    propertyFilters={issueFilters}
                    onChange={(filters) => setAlertFormValue('properties', [...filters, ...exceptionFilters])}
                    pageKey={`error-tracking-platform-alert-${logic.key}-issue`}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.ErrorTrackingIssues]}
                    excludedProperties={{ [TaxonomicFilterGroupType.ErrorTrackingIssues]: UNSUPPORTED_FILTER_KEYS }}
                    staticValueOptions={(key) =>
                        key === 'severity' ? ISSUE_SEVERITY_OPTIONS.map(({ value }) => ({ name: value })) : null
                    }
                    propertyGroupType={FilterLogicalOperator.And}
                    hasRowOperator={false}
                    sendAllKeyUpdates
                    disablePopover
                    buttonSize="small"
                />
            </section>
            <section aria-label="Exception filters" className="flex flex-col gap-3">
                <h3 className="text-sm font-semibold mb-0">Exception filters</h3>
                <PropertyFilters
                    propertyFilters={exceptionFilters}
                    onChange={(filters) => setAlertFormValue('properties', [...issueFilters, ...filters])}
                    pageKey={`error-tracking-platform-alert-${logic.key}`}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                    excludedProperties={{
                        [TaxonomicFilterGroupType.EventProperties]: [...UNSUPPORTED_FILTER_KEYS, ...ISSUE_FILTER_KEYS],
                    }}
                    eventNames={['$exception']}
                    propertyGroupType={FilterLogicalOperator.And}
                    hasRowOperator={false}
                    sendAllKeyUpdates
                    disablePopover
                    buttonSize="small"
                />
            </section>
        </div>
    )
}
