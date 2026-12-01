import { ComponentProps, ReactNode, SyntheticEvent, useRef, useState } from 'react'

import { Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

// Hover cards sit on names and times that appear all over a page, so one only opens once the pointer settles.
const OPEN_DELAY_MS = 500
const CLOSE_DELAY_MS = 150

// The card portals out of the DOM, but React still bubbles its events through the trigger's parents,
// which are often clickable (a comment row, a reply summary, a table row), so the card keeps them to itself.
const stopPropagation = (event: SyntheticEvent): void => event.stopPropagation()

type PopoverContentProps = ComponentProps<typeof PopoverContent>
type OpenChangeHandler = NonNullable<ComponentProps<typeof Popover>['onOpenChange']>

interface QuillHoverCardProps extends Pick<PopoverContentProps, 'side' | 'align' | 'arrow' | 'className'> {
    children: ReactNode
    content: ReactNode
    disabled?: boolean
}

/** A card that opens on a settled hover over inline content. It can hold buttons and links, unlike a tooltip. */
export function QuillHoverCard({
    children,
    content,
    side = 'top',
    align,
    arrow,
    className,
    disabled = false,
}: QuillHoverCardProps): JSX.Element {
    const [open, setOpen] = useState(false)
    const lastPointerType = useRef<string | null>(null)

    // Base UI keeps a popover open after the pointer leaves when a press on the trigger opened it. A trigger often
    // sits inside a clickable row, so a mouse click that is meant for the row would pin the card open. Touch and
    // keyboard cannot hover, so a press stays their way to open the card. A keyboard press has a click detail of 0.
    const handleOpenChange: OpenChangeHandler = (nextOpen, details) => {
        const isMousePress = lastPointerType.current === 'mouse'
        if (details.reason === 'trigger-press' && isMousePress && details.event.detail !== 0) {
            details.cancel()
            return
        }
        setOpen(nextOpen)
    }

    return (
        <Popover open={open && !disabled} onOpenChange={handleOpenChange}>
            <PopoverTrigger
                openOnHover
                delay={OPEN_DELAY_MS}
                closeDelay={CLOSE_DELAY_MS}
                nativeButton={false}
                render={<span />}
                onPointerDown={(event) => {
                    lastPointerType.current = event.pointerType
                }}
            >
                {children}
            </PopoverTrigger>
            <PopoverContent
                side={side}
                align={align}
                arrow={arrow}
                initialFocus={false}
                className={className}
                onClick={stopPropagation}
                onPointerDown={stopPropagation}
                onMouseDown={stopPropagation}
            >
                {content}
            </PopoverContent>
        </Popover>
    )
}
