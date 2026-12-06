import { useRef, useState } from 'react'

import { Kbd, cn } from '@posthog/quill'

export function TodayPlaceSectionTitle({
    initial,
    onCommit,
    onCancel,
}: {
    initial: string
    onCommit: (label: string) => void
    onCancel: () => void
}): JSX.Element {
    const [value, setValue] = useState(initial)
    const doneRef = useRef(false)

    const finish = (commit: boolean): void => {
        if (doneRef.current) {
            return
        }
        doneRef.current = true
        const label = value.trim()
        if (commit && label) {
            onCommit(label)
        } else {
            onCancel()
        }
    }

    return (
        <span className="relative mx-px flex h-7 w-full min-w-0 items-center">
            <input
                autoFocus
                value={value}
                placeholder="Section name"
                aria-label="Section name"
                maxLength={40}
                onFocus={(event) => event.currentTarget.select()}
                onChange={(event) => setValue(event.currentTarget.value)}
                onBlur={() => finish(true)}
                onMouseDownCapture={(event) => event.stopPropagation()}
                onPointerDownCapture={(event) => event.stopPropagation()}
                onKeyDown={(event) => {
                    event.stopPropagation()
                    if (event.key === 'Enter') {
                        event.preventDefault()
                        finish(true)
                    } else if (event.key === 'Escape') {
                        event.preventDefault()
                        finish(false)
                    }
                }}
                className={cn(
                    'h-7 w-full min-w-0 rounded-md border-0 bg-[var(--fill-hover)] py-0 ps-[7px] pe-9',
                    'text-xxs font-semibold tracking-[0.075em] text-foreground uppercase caret-[var(--primary)]',
                    'outline-none placeholder:font-medium placeholder:text-muted-foreground/70 placeholder:normal-case placeholder:tracking-normal placeholder:text-xs'
                )}
            />
            <Kbd className="pointer-events-none absolute end-1.5 opacity-70">↵</Kbd>
        </span>
    )
}
