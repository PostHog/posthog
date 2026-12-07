import { type ComponentType, useState } from 'react'

import type { OptionEditorProps, OptionValue } from '../vizTypes'

type Seen = { saved: string | undefined; version: number; sent: { saved: string | undefined } | null }

/** Restarts a kind's own form when its option changes from outside it, such as on undo, so no stale draft is saved. */
export function ChartOptionCustom({
    Editor,
    value,
    onChange,
}: {
    Editor: ComponentType<OptionEditorProps<OptionValue>>
    value: OptionValue | undefined
    onChange: (value: OptionValue | undefined) => void
}): JSX.Element {
    const saved = JSON.stringify(value)
    const [seen, setSeen] = useState<Seen>({ saved, version: 0, sent: null })
    if (saved !== seen.saved) {
        const fromForm = seen.sent !== null && seen.sent.saved === saved
        setSeen({ saved, version: fromForm ? seen.version : seen.version + 1, sent: null })
    }
    return (
        <Editor
            key={seen.version}
            value={value}
            onChange={(next) => {
                setSeen((current) => ({ ...current, sent: { saved: JSON.stringify(next) } }))
                onChange(next)
            }}
            disabledReason={null}
        />
    )
}
