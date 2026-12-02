import './PropertyFilter.css'

import { useValues } from 'kea'
import { useMemo, useState } from 'react'

import { IconPlus, IconX } from '@posthog/icons'
import { Button, ButtonGroup, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { propertyDefinitionsModel } from '~/models/propertyDefinitionsModel'
import { PropertyDefinitionType } from '~/types'

import { FilterActionButtons } from '../bar/FilterActionButtons'
import { FilterPillContent } from '../bar/FilterPillContent'
import { type FilterControlProps, INCOMPLETE_LABEL } from '../filterDefinition'
import { ConditionEditor } from './ConditionEditor'
import type {
    PropertyFilterConfig,
    PropertyFilterSource,
    PropertyFilterValue,
    PropertyValues,
} from './propertyFilterSpec'
import {
    COHORT_OPERATORS,
    type OperatorOption,
    type PropertyCondition,
    describeCondition,
    isCompleteCondition,
    operatorsFor,
} from './propertyOperators'
import { useConditionDrafts } from './useConditionDrafts'

const DEFINITION_TYPES: Record<Exclude<PropertyFilterSource, 'cohort'>, PropertyDefinitionType> = {
    event: PropertyDefinitionType.Event,
    person: PropertyDefinitionType.Person,
    session: PropertyDefinitionType.Session,
    group: PropertyDefinitionType.Group,
}

function summary(conditions: PropertyCondition[], options: OperatorOption[]): JSX.Element | undefined {
    if (conditions.length === 0) {
        return undefined
    }
    if (conditions.length > 1) {
        return <span>{conditions.length} conditions</span>
    }
    const shown = describeCondition(conditions[0], options)
    return (
        <>
            <span className="PropertyFilter__operator">{shown.operator}</span>
            {shown.value}
        </>
    )
}

export function PropertyFilter({
    filter,
    value = [],
    onChange,
    defaultOpen,
    values,
    actions,
}: FilterControlProps<PropertyFilterConfig, PropertyFilterValue> & { values?: PropertyValues }): JSX.Element {
    const { describeProperty } = useValues(propertyDefinitionsModel)
    const { key, source, groupTypeIndex } = filter.config
    const loadValues = useMemo(
        () => (values ? (search: string, signal: AbortSignal) => values(filter.config, search, signal) : undefined),
        [values, filter.config]
    )
    const options =
        source === 'cohort'
            ? COHORT_OPERATORS
            : operatorsFor(describeProperty(key, DEFINITION_TYPES[source], groupTypeIndex))
    const { drafts, editing, edit, editFirstIncomplete, change, add, remove } = useConditionDrafts(
        value,
        options[0].operator,
        onChange
    )
    const [open, setOpen] = useState(!!defaultOpen)
    const changeOpen = (next: boolean): void => {
        setOpen(next)
        // Conditions apply as they are picked, so reopening shows them folded unless one still needs a value.
        if (next) {
            editFirstIncomplete()
        }
    }

    return (
        <Popover open={open} onOpenChange={changeOpen}>
            <PopoverTrigger render={<Button size="sm" variant="outline" data-attr="dashboard-v2-filter-property" />}>
                <FilterPillContent label={filter.label ?? key} summary={summary(value, options)} />
            </PopoverTrigger>
            <PopoverContent align="start" className="PropertyFilter__popover gap-2">
                <span className="PropertyFilter__title">{filter.label ?? key}</span>
                {drafts.map((draft, index) => (
                    <div key={draft.id} className="PropertyFilter__row">
                        <span className="PropertyFilter__joiner">{index === 0 ? 'where' : 'and'}</span>
                        <div className="PropertyFilter__condition">
                            {draft.id === editing ? (
                                <ConditionEditor
                                    options={options}
                                    draft={draft}
                                    loadValues={loadValues}
                                    onChange={change}
                                />
                            ) : (
                                <ButtonGroup className="PropertyFilter__summary-group">
                                    <Button
                                        size="sm"
                                        variant="outline"
                                        className="PropertyFilter__summary justify-start"
                                        data-attr="dashboard-v2-filter-condition"
                                        onClick={() => edit(draft.id)}
                                    >
                                        {summary(isCompleteCondition(draft) ? [draft] : [], options) ?? (
                                            <span className="PropertyFilter__incomplete">{INCOMPLETE_LABEL}</span>
                                        )}
                                    </Button>
                                    <Button
                                        size="icon-sm"
                                        variant="outline"
                                        aria-label="Remove condition"
                                        tooltip="Remove condition"
                                        onClick={() => remove(draft.id)}
                                    >
                                        <IconX />
                                    </Button>
                                </ButtonGroup>
                            )}
                        </div>
                    </div>
                ))}
                <div className="PropertyFilter__footer">
                    {source !== 'cohort' && (
                        <Button
                            size="sm"
                            data-attr="dashboard-v2-filter-add-condition"
                            disabledReason={
                                drafts.every(isCompleteCondition) ? undefined : 'Finish this condition first'
                            }
                            onClick={add}
                        >
                            <IconPlus />
                            And
                        </Button>
                    )}
                    <span className="PropertyFilter__actions">
                        <FilterActionButtons actions={actions} onClose={() => changeOpen(false)} />
                        <Button
                            size="sm"
                            variant="primary"
                            data-attr="dashboard-v2-filter-done"
                            onClick={() => changeOpen(false)}
                        >
                            Done
                        </Button>
                    </span>
                </div>
            </PopoverContent>
        </Popover>
    )
}
