import './ConditionEditor.css'

import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import type { OptionsLoader } from '../pickers/useSearchedOptions'
import { type ValueOption, ValueList } from '../pickers/ValueList'
import type { OperatorOption } from './propertyOperators'
import { TypedValue } from './TypedValue'
import type { Draft } from './useConditionDrafts'

export function ConditionEditor({
    options,
    draft,
    loadValues,
    onChange,
}: {
    options: OperatorOption[]
    draft: Draft
    loadValues?: OptionsLoader<ValueOption>
    onChange: (draft: Draft) => void
}): JSX.Element {
    // A draft made before the property's type loaded can hold an operator the type does not offer. The first offered
    // one shows instead, and is the one a value is saved with.
    const option = options.find((candidate) => candidate.operator === draft.operator) ?? options[0]
    const pickOperator = (operator: unknown): void => {
        const next = options.find((candidate) => candidate.operator === operator)
        if (!next) {
            return
        }
        const keep = next.input === option.input && next.input !== 'none'
        onChange({ id: draft.id, operator: next.operator, value: keep ? draft.value : undefined })
    }
    return (
        <>
            <Select
                items={options.map(({ operator, label }) => ({ value: operator, label }))}
                value={option.operator}
                onValueChange={pickOperator}
            >
                <SelectTrigger size="sm" className="ConditionEditor__operator" data-attr="dashboard-v2-filter-operator">
                    <SelectValue />
                </SelectTrigger>
                <SelectContent>
                    {options.map((candidate) => (
                        <SelectItem key={candidate.operator} value={candidate.operator}>
                            {candidate.label}
                        </SelectItem>
                    ))}
                </SelectContent>
            </Select>
            {option.input === 'list' && (
                <ValueList
                    load={loadValues}
                    selected={Array.isArray(draft.value) ? draft.value : []}
                    onChange={(picked) => onChange({ ...draft, operator: option.operator, value: picked })}
                />
            )}
            {(option.input === 'text' || option.input === 'number') && (
                <TypedValue
                    key={`${draft.id}-${option.operator}`}
                    option={option}
                    value={draft.value}
                    onChange={(next) => onChange({ ...draft, operator: option.operator, value: next })}
                />
            )}
        </>
    )
}
