import type { Popover } from '@posthog/quill'

// Lemon pickers inside a quill popover open their own popovers in a portal. Pressing or focusing inside
// one is outside the quill popover as far as Base UI can tell, so those dismissals are cancelled here,
// the way the Lemon menu used CLICK_OUTSIDE_BLOCK_CLASS.
export type PopoverChangeDetails = Parameters<NonNullable<React.ComponentProps<typeof Popover>['onOpenChange']>>[1]

export function keepOpenForNestedPopovers(open: boolean, details: PopoverChangeDetails): void {
    if (open || (details.reason !== 'outside-press' && details.reason !== 'focus-out')) {
        return
    }
    const event = details.event as (Event & { relatedTarget?: EventTarget | null }) | undefined
    const target = details.reason === 'focus-out' ? event?.relatedTarget : event?.target
    if (target instanceof Element && target.closest('.Popover, .LemonModal__layout')) {
        details.cancel()
    }
}
