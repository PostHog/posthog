import { type ComponentType, useId } from 'react'

import { Field, FieldLabel, FieldLegend, FieldSet, Switch } from '@posthog/quill'

import { type ChartOptionField, optionSlug } from '../chartOptionFields'
import type { OptionEditorProps } from '../vizTypes'
import { ChartOptionChoice } from './ChartOptionChoice'
import { ChartOptionInput } from './ChartOptionInput'

export function ChartOption({
    field,
    value,
    Editor,
    accepts,
    onChange,
}: {
    field: ChartOptionField
    value: unknown
    /** The chart kind's own form, for a `custom` field. */
    Editor?: ComponentType<OptionEditorProps<unknown>>
    accepts: (value: unknown) => boolean
    onChange: (value: unknown) => void
}): JSX.Element | null {
    const id = useId()
    if (field.control === 'custom') {
        return Editor ? (
            <FieldSet className="ChartOptions__group">
                <FieldLegend variant="label">{field.label}</FieldLegend>
                <Editor value={value} onChange={onChange} disabledReason={null} />
            </FieldSet>
        ) : null
    }
    return (
        <Field orientation="horizontal" className="ChartOptions__row">
            <FieldLabel htmlFor={id}>{field.label}</FieldLabel>
            {field.control === 'switch' ? (
                <Switch
                    id={id}
                    data-attr={`dashboard-v2-chart-editor-option-${optionSlug(field.key)}`}
                    checked={value === true}
                    onCheckedChange={onChange}
                />
            ) : field.control === 'choice' ? (
                <ChartOptionChoice
                    id={id}
                    optionKey={field.key}
                    choices={field.choices}
                    value={value}
                    onChange={onChange}
                />
            ) : (
                <ChartOptionInput
                    id={id}
                    optionKey={field.key}
                    type={field.control}
                    value={value}
                    accepts={accepts}
                    onChange={onChange}
                />
            )}
        </Field>
    )
}
