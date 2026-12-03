import clsx from 'clsx'
import { useState } from 'react'

import { formatDataframeCellValue } from './notebookDataframePagination'

// A truncated cell stays on one line (ellipsis) until the user opens it. Hover surfaces the full
// value as a native tooltip; double-click toggles the full value wrapped inline, so a long string
// doesn't force the whole row tall by default.
export function NotebookDataframeCell({ value, truncate }: { value: unknown; truncate?: boolean }): JSX.Element {
    const [expanded, setExpanded] = useState(false)
    const text = formatDataframeCellValue(value)
    if (!truncate) {
        return <span className="font-mono text-xs">{text}</span>
    }
    return (
        <span
            className={clsx(
                'font-mono text-xs',
                expanded ? 'whitespace-pre-wrap break-words select-text' : 'inline-block max-w-xs truncate align-bottom'
            )}
            title={!expanded && text ? text : undefined}
            onDoubleClick={() => setExpanded((prev) => !prev)}
        >
            {text}
        </span>
    )
}
