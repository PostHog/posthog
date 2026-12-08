import './PropertyBuilder.css'

import { useMemo, useState } from 'react'

import { IconChevronLeft } from '@posthog/icons'
import { Badge, Button } from '@posthog/quill'

import { ConditionEditor } from './ConditionEditor'
import type { PropertyFilterConfig, PropertyValues } from './propertyFilterSpec'
import { type PropertyCondition, isCompleteCondition } from './propertyOperators'
import type { Draft } from './useConditionDrafts'
import { usePropertyOperators } from './usePropertyOperators'

export function PropertyBuilder({
    label,
    kindLabel,
    config,
    values,
    onBack,
    onAdd,
}: {
    label: string
    kindLabel?: string
    config: PropertyFilterConfig
    values?: PropertyValues
    onBack: () => void
    onAdd: (value: PropertyCondition[]) => void
}): JSX.Element {
    const { key, source } = config
    const loadValues = useMemo(() => values?.({ key, source }), [values, key, source])
    const operators = usePropertyOperators(config)
    const [draft, setDraft] = useState<Draft>({ id: 0, operator: operators[0].operator })
    // The operators can change once the property's type loads. The editor then shows the first one, so that is the
    // one the filter is added with.
    const operator = operators.some((candidate) => candidate.operator === draft.operator)
        ? draft.operator
        : operators[0].operator
    const condition: PropertyCondition = { operator, value: draft.value }
    const picked = Array.isArray(draft.value) ? draft.value.length : 0
    const complete = isCompleteCondition(condition)
    return (
        <div className="PropertyBuilder" data-attr="dashboard-v2-property-builder">
            <div className="PropertyBuilder__heading">
                <Button size="icon-sm" aria-label="Back to values" tooltip="Back to values" onClick={onBack}>
                    <IconChevronLeft />
                </Button>
                <span className="PropertyBuilder__title">{label}</span>
                {kindLabel && <Badge className="PropertyBuilder__source">{kindLabel}</Badge>}
            </div>
            <div className="PropertyBuilder__condition">
                <ConditionEditor options={operators} draft={draft} loadValues={loadValues} onChange={setDraft} />
            </div>
            <div className="PropertyBuilder__footer">
                {picked > 0 && <span className="PropertyBuilder__count">{picked} picked</span>}
                <Button
                    size="sm"
                    variant="primary"
                    className="PropertyBuilder__add"
                    data-attr="dashboard-v2-property-builder-add"
                    disabledReason={complete ? undefined : 'Pick a value first'}
                    onClick={() => complete && onAdd([condition])}
                >
                    Add filter
                </Button>
            </div>
        </div>
    )
}
