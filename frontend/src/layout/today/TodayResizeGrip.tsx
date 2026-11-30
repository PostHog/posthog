import { useActions } from 'kea'

import { ResizeGrip, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'
import { cn } from 'lib/utils/css-classes'

// Long enough that a pointer passing over the edge on its way somewhere else does not open the tooltip.
const TOOLTIP_DELAY_MS = 800

export function TodayResizeGrip({
    resizerProps,
    tooltipSide,
    className,
    'aria-label': ariaLabel,
    'data-attr': dataAttr,
}: {
    resizerProps: ResizerLogicProps
    tooltipSide: 'left' | 'right'
    className?: string
    'aria-label': string
    'data-attr': string
}): JSX.Element {
    const { beginResize } = useActions(resizerLogic(resizerProps))
    return (
        <Tooltip trackCursorAxis="y">
            <TooltipTrigger
                delay={TOOLTIP_DELAY_MS}
                render={
                    <ResizeGrip
                        // The side panel sits outside the shell's quill scope, so the grip carries its own tokens.
                        data-quill
                        aria-label={ariaLabel}
                        className={cn(
                            'absolute inset-y-0 z-[var(--z-resizer)] select-none bg-transparent [--quill-resizable-hit-size:0.5rem]',
                            className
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
