import { useActions, useValues } from 'kea'

import { ResizeGrip, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { cn } from 'lib/utils/css-classes'

// Long enough that a pointer passing over the edge on its way somewhere else does not open the tooltip.
const TOOLTIP_DELAY_MS = 800

const PLACEMENT_CLASSES = {
    // The grip is as wide as the 1px border, so its edge meets the border's edge. A half-width shift would put the
    // pill half a pixel off the line.
    'end-border': 'end-0',
    // Centered in the 4px gap at the start edge. The hit area matches the gap, so it does not cover the scrollbar
    // beside it.
    'start-gap': 'start-0.5 -translate-x-1/2 rtl:translate-x-1/2 [--quill-resizable-hit-size:0.25rem]',
} as const

export function TodayResizeGrip({
    resizerProps,
    tooltipSide,
    tooltipDelay = TOOLTIP_DELAY_MS,
    placement,
    'aria-label': ariaLabel,
    'data-attr': dataAttr,
}: {
    resizerProps: ResizerLogicProps
    tooltipSide: 'inline-start' | 'inline-end'
    tooltipDelay?: number
    placement: keyof typeof PLACEMENT_CLASSES
    'aria-label': string
    'data-attr': string
}): JSX.Element {
    const logic = resizerLogic(resizerProps)
    const { isResizeInProgress } = useValues(logic)
    const { beginResize } = useActions(logic)
    return (
        // The tooltip follows the pointer along the edge, so it stays beside the spot the user is about to drag.
        <Tooltip trackCursorAxis="y">
            <TooltipTrigger
                delay={tooltipDelay}
                render={
                    <ResizeGrip
                        // The side panel sits outside the shell's quill scope, so the grip carries its own tokens.
                        data-quill
                        data-resizing={isResizeInProgress || undefined}
                        aria-label={ariaLabel}
                        className={cn(
                            // Above the shell's seam lines, which draw at --z-layout-navbar-under, so no line
                            // crosses the pill.
                            'absolute inset-y-0 z-[var(--z-layout-navbar)] select-none bg-transparent [--quill-resizable-hit-size:0.5rem]',
                            // A drag turns off pointer events on the page, which drops the grip's hover look, so the
                            // drag keeps it here.
                            'data-[resizing]:after:bg-[color-mix(in_oklab,var(--primary)_10%,transparent)] data-[resizing]:*:bg-[color-mix(in_oklab,var(--primary)_80%,transparent)]',
                            PLACEMENT_CLASSES[placement]
                        )}
                        data-attr={dataAttr}
                        onMouseDown={(event) => {
                            if (event.button === 0) {
                                event.preventDefault()
                                beginResize(event.pageX)
                            }
                        }}
                    />
                }
            />
            <TooltipContent side={tooltipSide} sideOffset={8}>
                Drag to resize. Double-click to reset.
            </TooltipContent>
        </Tooltip>
    )
}
