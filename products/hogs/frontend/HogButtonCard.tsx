import './hogChatEvent.scss'

import { type ReactElement, useId, useState } from 'react'

import { Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

export function HogButtonCard({
    card,
    inactive = false,
    wrap,
    children,
}: {
    card: string
    inactive?: boolean
    wrap?: (trigger: ReactElement) => ReactElement
    children: ReactElement
}): JSX.Element {
    const [open, setOpen] = useState(false)
    const id = useId()
    if (inactive && open) {
        setOpen(false)
    }
    const trigger = <PopoverTrigger openOnHover delay={500} closeDelay={150} aria-describedby={id} render={children} />
    return (
        <Popover
            open={open && !inactive}
            onOpenChange={(next, details) => {
                if (details.reason === 'trigger-press') {
                    details.cancel()
                    return
                }
                setOpen(next)
            }}
        >
            {wrap ? wrap(trigger) : trigger}
            <PopoverContent side="top" initialFocus={false} className="HogsButtonCard">
                {card}
            </PopoverContent>
            <span id={id} className="sr-only">
                {card}
            </span>
        </Popover>
    )
}
