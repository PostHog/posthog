import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import { choiceLabel, optionSlug } from '../chartOptionFields'
import type { OptionValue } from '../vizTypes'

/** Unset, it shows the first choice, which is what a chart draws by default. */
export function ChartOptionChoice({
    id,
    optionKey,
    choices,
    value,
    onChange,
}: {
    id: string
    optionKey: string
    choices: string[]
    value: OptionValue | undefined
    onChange: (value: string) => void
}): JSX.Element {
    const dataAttr = `dashboard-v2-chart-editor-option-${optionSlug(optionKey)}`
    return (
        <Select
            items={choices.map((choice) => ({ value: choice, label: choiceLabel(choice) }))}
            value={typeof value === 'string' ? value : choices[0]}
            onValueChange={(picked) => typeof picked === 'string' && onChange(picked)}
        >
            <SelectTrigger id={id} size="sm" data-attr={dataAttr}>
                <SelectValue />
            </SelectTrigger>
            <SelectContent>
                {choices.map((choice) => (
                    <SelectItem key={choice} value={choice} data-attr={`${dataAttr}-${choice}`}>
                        {choiceLabel(choice)}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
