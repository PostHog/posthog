import './ChartOptions.css'

import { type ChartOptionField, optionAt } from '../chartOptionFields'
import type { VizDefinition } from '../vizTypes'
import { ChartOption } from './ChartOption'

export function ChartOptions({
    fields,
    values,
    editors,
    accepts,
    onChange,
}: {
    fields: ChartOptionField[]
    values: Record<string, unknown>
    editors: VizDefinition['optionEditors']
    accepts: (key: string, value: unknown) => boolean
    onChange: (key: string, value: unknown) => void
}): JSX.Element {
    return (
        <div className="ChartOptions">
            {fields.map((field) => (
                <ChartOption
                    key={field.key}
                    field={field}
                    value={optionAt(values, field.key)}
                    Editor={editors?.[field.key]}
                    accepts={(value) => accepts(field.key, value)}
                    onChange={(value) => onChange(field.key, value)}
                />
            ))}
        </div>
    )
}
