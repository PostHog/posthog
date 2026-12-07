import { useState } from 'react'

import { Input } from '@posthog/quill'

import { optionSlug } from '../chartOptionFields'
import type { OptionValue } from '../vizTypes'

/** Saves when the field loses focus or on Enter, so typing does not save the dashboard once per keystroke. */
export function ChartOptionInput({
    id,
    optionKey,
    type,
    value,
    accepts,
    onChange,
}: {
    id: string
    optionKey: string
    type: 'number' | 'text'
    value: OptionValue | undefined
    /** Whether the chart takes this value. One it does not take stays in the field, marked, and is not saved. */
    accepts: (value: string | number | undefined) => boolean
    onChange: (value: string | number | undefined) => void
}): JSX.Element {
    // A number field reports text it cannot read, such as `1e`, as empty, which would save as "unset".
    const [draft, setDraft] = useState<{ text: string; unreadable: boolean } | null>(null)
    const shown = draft?.text ?? (value === undefined ? '' : String(value))
    const typed = shown.trim() === '' ? undefined : type === 'number' ? Number(shown) : shown
    const rejected = draft !== null && (draft.unreadable || !accepts(typed))
    const save = (): void => {
        if (draft !== null && !rejected) {
            onChange(typed)
            setDraft(null)
        }
    }
    return (
        <Input
            id={id}
            size="sm"
            type={type}
            className={`ChartOptions__input ChartOptions__input--${type}`}
            data-attr={`dashboard-v2-chart-editor-option-${optionSlug(optionKey)}`}
            placeholder={type === 'number' ? 'Auto' : undefined}
            aria-invalid={rejected || undefined}
            value={shown}
            onChange={(event) => setDraft({ text: event.target.value, unreadable: event.target.validity.badInput })}
            onBlur={save}
            onKeyDown={(event) => event.key === 'Enter' && save()}
        />
    )
}
