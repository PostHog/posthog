import { useState } from 'react'

import { IconEmojiAdd } from '@posthog/icons'
import { Popover, PopoverContent, PopoverTrigger } from '@posthog/quill'

import { QuillEmojiPickerPanel } from 'lib/components/EmojiPicker/QuillEmojiPickerPanel'

interface QuillEmojiPickerPopoverProps {
    onSelect: (emoji: string) => void
    /** The icon-only button that opens the picker, without children. It shows the emoji icon. */
    trigger: JSX.Element
    /** Which edge of the trigger the picker lines up with. `start` grows it toward the inline end, away from a sidebar. */
    align?: 'start' | 'end'
}

export function QuillEmojiPickerPopover({
    onSelect,
    trigger,
    align = 'end',
}: QuillEmojiPickerPopoverProps): JSX.Element {
    const [open, setOpen] = useState(false)

    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger render={trigger}>
                <IconEmojiAdd />
            </PopoverTrigger>
            <PopoverContent align={align} className="w-auto p-0">
                <QuillEmojiPickerPanel
                    onEmojiSelect={(emoji) => {
                        onSelect(emoji)
                        setOpen(false)
                    }}
                />
            </PopoverContent>
        </Popover>
    )
}
