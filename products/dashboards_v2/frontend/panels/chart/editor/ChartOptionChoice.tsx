import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import { choiceLabel, optionSlug } from '../chartOptionFields'
import type { OptionValue } from '../vizTypes'

export function ChartOptionChoice({
    id,
    optionKey,
    choices,
    labels,
    value,
    onChange,
}: {
    id: string
    optionKey: string
    choices: string[]
    labels?: Record<string, string>
    value: OptionValue | undefined
    onChange: (value: string) => void
}): JSX.Element {
    const dataAttr = `dashboard-v2-chart-editor-option-${optionSlug(optionKey)}`
    return (
        <Select
            items={choices.map((choice) => ({ value: choice, label: choiceLabel(choice, labels) }))}
            value={typeof value === 'string' ? value : choices[0]}
            onValueChange={(picked) => typeof picked === 'string' && onChange(picked)}
        >
            <SelectTrigger id={id} size="sm" data-attr={dataAttr}>
                <SelectValue />
            </SelectTrigger>
            <SelectContent>
                {choices.map((choice) => (
                    <SelectItem key={choice} value={choice} data-attr={`${dataAttr}-${choice}`}>
                        {choiceLabel(choice, labels)}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
