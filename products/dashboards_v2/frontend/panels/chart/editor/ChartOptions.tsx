import './ChartOptions.css'

import { useId } from 'react'

import { Field, FieldLabel, Switch } from '@posthog/quill'

import type { ChartOptionField } from '../chartOptionFields'
import { ChartOptionChoice } from './ChartOptionChoice'

/** A row for each option of a kind of chart: its name, then its control. A change saves at once. */
export function ChartOptions({
    fields,
    values,
    onChange,
}: {
    fields: ChartOptionField[]
    values: Record<string, unknown>
    onChange: (key: string, value: unknown) => void
}): JSX.Element {
    const id = useId()
    return (
        <div className="ChartOptions">
            {fields.map((field) => {
                const controlId = `${id}-${field.key}`
                return (
                    <Field key={field.key} orientation="horizontal" className="ChartOptions__row">
                        <FieldLabel htmlFor={controlId}>{field.label}</FieldLabel>
                        {field.control === 'switch' ? (
                            <Switch
                                id={controlId}
                                data-attr={`dashboard-v2-chart-editor-option-${field.key}`}
                                checked={values[field.key] === true}
                                onCheckedChange={(checked) => onChange(field.key, checked)}
                            />
                        ) : (
                            <ChartOptionChoice
                                id={controlId}
                                optionKey={field.key}
                                choices={field.choices}
                                value={values[field.key]}
                                onChange={(value) => onChange(field.key, value)}
                            />
                        )}
                    </Field>
                )
            })}
        </div>
    )
}
