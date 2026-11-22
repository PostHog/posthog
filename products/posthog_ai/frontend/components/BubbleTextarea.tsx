import type { KeyboardEvent } from 'react'

export interface BubbleTextareaProps {
    value: string
    onChange: (value: string) => void
    onKeyDown: (event: KeyboardEvent<HTMLTextAreaElement>) => void
    disabled?: boolean
}

export function BubbleTextarea({ value, onChange, onKeyDown, disabled }: BubbleTextareaProps): JSX.Element {
    return (
        <div className="grid">
            {/* A zero-width space keeps a final empty line from collapsing, so the bubble grows on Shift+Enter. */}
            <div aria-hidden className="invisible col-start-1 row-start-1 whitespace-pre-wrap break-words">
                {`${value}​`}
            </div>
            <textarea
                value={value}
                onChange={(event) => onChange(event.currentTarget.value)}
                onKeyDown={onKeyDown}
                autoFocus
                rows={1}
                disabled={disabled}
                aria-label="Edit message"
                className="col-start-1 row-start-1 w-0 min-w-full resize-none overflow-hidden border-0 bg-transparent p-0 m-0 outline-none whitespace-pre-wrap break-words [font:inherit] [color:inherit] [letter-spacing:inherit] disabled:opacity-60"
            />
        </div>
    )
}
