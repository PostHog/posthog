import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@posthog/quill'

import { choiceLabel } from '../chartOptionFields'

/** An option with a few named values. Unset, it shows the first one, which is what a chart draws by default. */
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
    value: unknown
    onChange: (value: string) => void
}): JSX.Element {
    return (
        <Select
            items={choices.map((choice) => ({ value: choice, label: choiceLabel(choice) }))}
            value={typeof value === 'string' ? value : choices[0]}
            onValueChange={(picked) => typeof picked === 'string' && onChange(picked)}
        >
            <SelectTrigger id={id} size="sm" data-attr={`dashboard-v2-chart-editor-option-${optionKey}`}>
                <SelectValue />
            </SelectTrigger>
            <SelectContent>
                {choices.map((choice) => (
                    <SelectItem
                        key={choice}
                        value={choice}
                        data-attr={`dashboard-v2-chart-editor-option-${optionKey}-${choice}`}
                    >
                        {choiceLabel(choice)}
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
