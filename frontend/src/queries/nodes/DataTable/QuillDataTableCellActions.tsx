import { useState } from 'react'

import { IconEllipsis } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

/** A cell's actions behind a "…" button, as LemonTable shows `cellActions` in a `More` popover. */
export function QuillDataTableCellActions({ children }: { children: React.ReactNode }): JSX.Element {
    const [open, setOpen] = useState(false)

    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger
                render={
                    <Button
                        size="icon-xs"
                        aria-label="More actions"
                        tooltip="More actions"
                        className="opacity-0 group-hover/cell:opacity-100 focus-visible:opacity-100 data-[popup-open]:opacity-100"
                    >
                        <IconEllipsis />
                    </Button>
                }
            />
            {/* An action opens a modal or changes the mapping, so any click inside closes the popover, as the Lemon one does. */}
            <PopoverContent align="end" className="w-auto p-1" onClick={() => setOpen(false)}>
                {children}
            </PopoverContent>
        </Popover>
    )
}
