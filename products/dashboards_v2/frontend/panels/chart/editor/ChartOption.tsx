import { type ComponentType, useId } from 'react'

import { Field, FieldLabel, FieldLegend, FieldSet, Switch } from '@posthog/quill'

import { type ChartOptionField, optionFallback, optionSlug } from '../chartOptionFields'
import type { OptionEditorProps, OptionValue } from '../vizTypes'
import { ChartOptionChoice } from './ChartOptionChoice'
import { ChartOptionCustom } from './ChartOptionCustom'
import { ChartOptionInput } from './ChartOptionInput'

export function ChartOption({
    field,
    value,
    Editor,
    accepts,
    onChange,
}: {
    field: ChartOptionField
    value: OptionValue | undefined
    Editor?: ComponentType<OptionEditorProps<OptionValue>>
    accepts: (value: OptionValue | undefined) => boolean
    onChange: (value: OptionValue | undefined) => void
}): JSX.Element | null {
    const id = useId()
    const shown = value ?? optionFallback(field)
    if (field.control === 'custom') {
        return Editor ? (
            <FieldSet className="ChartOptions__group">
                <FieldLegend variant="label">{field.label}</FieldLegend>
                <ChartOptionCustom Editor={Editor} value={value} onChange={onChange} />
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
                    checked={shown === true}
                    onCheckedChange={onChange}
                />
            ) : field.control === 'choice' ? (
                <ChartOptionChoice
                    id={id}
                    optionKey={field.key}
                    choices={field.choices}
                    labels={field.labels}
                    value={shown}
                    onChange={onChange}
                />
            ) : (
                <ChartOptionInput
                    id={id}
                    optionKey={field.key}
                    type={field.control}
                    placeholder={field.control === 'number' ? String(field.default ?? 'Auto') : undefined}
                    value={value}
                    accepts={accepts}
                    onChange={onChange}
                />
            )}
        </Field>
    )
}
