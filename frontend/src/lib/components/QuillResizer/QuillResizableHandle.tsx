import { ResizableHandle, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { RESIZE_TOOLTIP, RESIZE_TOOLTIP_DELAY_MS } from './resizeTooltip'

export function QuillResizableHandle({
    groupOrientation,
    tooltipSide,
    'aria-label': ariaLabel,
    'data-attr': dataAttr,
}: {
    groupOrientation: 'horizontal' | 'vertical'
    tooltipSide: 'top' | 'bottom' | 'inline-start' | 'inline-end'
    'aria-label': string
    'data-attr': string
}): JSX.Element {
    return (
        <Tooltip trackCursorAxis={groupOrientation === 'horizontal' ? 'y' : 'x'}>
            <TooltipTrigger
                delay={RESIZE_TOOLTIP_DELAY_MS}
                render={<ResizableHandle withHandle aria-label={ariaLabel} data-attr={dataAttr} />}
            />
            <TooltipContent side={tooltipSide} sideOffset={8}>
                {RESIZE_TOOLTIP}
            </TooltipContent>
        </Tooltip>
    )
}
