import { useActions, useValues } from 'kea'
import { type ComponentProps, forwardRef } from 'react'

import { ResizeGrip } from '@posthog/quill'

import { ResizerLogicProps, resizerLogic } from 'lib/lemon-ui/Resizer/resizerLogic'

export type QuillResizerProps = Omit<ComponentProps<typeof ResizeGrip>, 'orientation' | 'onMouseDown'> & {
    resizerProps: ResizerLogicProps
}

/**
 * The quill look for an edge that `resizerLogic` drags and keeps: the counterpart of the Lemon `Resizer`.
 * The caller places it on the edge. It forwards its ref, so it can be a `TooltipTrigger` render target.
 */
export const QuillResizer = forwardRef<HTMLDivElement, QuillResizerProps>(function QuillResizer(
    { resizerProps, ...props },
    ref
) {
    const logic = resizerLogic(resizerProps)
    const { isVertical } = useValues(logic)
    const { beginResize } = useActions(logic)
    return (
        <ResizeGrip
            ref={ref}
            orientation={isVertical ? 'vertical' : 'horizontal'}
            {...props}
            onMouseDown={(event) => {
                if (event.button === 0) {
                    event.preventDefault()
                    beginResize(isVertical ? event.pageX : event.pageY)
                }
            }}
        />
    )
})
