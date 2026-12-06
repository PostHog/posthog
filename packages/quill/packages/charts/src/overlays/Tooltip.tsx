import { autoUpdate, flip, FloatingPortal, offset, shift, useFloating, type VirtualElement } from '@floating-ui/react'
import React, { createContext, useContext, useLayoutEffect, useMemo } from 'react'

import { useChartLayout } from '../core/chart-context'
import type { TooltipContext } from '../core/types'

interface TooltipProps<Ctx> {
    context: Ctx
    renderTooltip: (ctx: Ctx) => React.ReactNode
    placement?: 'follow-data' | 'top' | 'cursor'
    behind?: boolean
}

const TooltipCaptureContext = createContext<((ctx: TooltipContext) => void) | null>(null)
export const TooltipCaptureProvider = TooltipCaptureContext.Provider
const noCapture = (): void => {}

/** Test seam for `renderChart`. Called during render, so a chart that narrows the context after `Tooltip` wins. */
export function useTooltipCapture<Meta>(): (ctx: TooltipContext<Meta>) => void {
    return (useContext(TooltipCaptureContext) ?? noCapture) as (ctx: TooltipContext<Meta>) => void
}

const TOOLTIP_MIDDLEWARE = [offset(12), flip(), shift({ padding: 8 })]
const DEFAULT_TOOLTIP_Z_INDEX = 9999

export function Tooltip<Meta = unknown, Ctx extends TooltipContext<Meta> = TooltipContext<Meta>>({
    context,
    renderTooltip,
    placement = 'follow-data',
    behind = false,
}: TooltipProps<Ctx>): React.ReactElement {
    const { theme } = useChartLayout()
    useTooltipCapture<Meta>()(context)
    const themeZIndex = theme.tooltipZIndex ?? DEFAULT_TOOLTIP_Z_INDEX
    // calc() because a theme can give the z-index as a CSS variable.
    const zIndex = behind ? `calc(${themeZIndex} - 1)` : themeZIndex
    const { left: canvasLeft, top: canvasTop } = context.canvasBounds
    // `cursor` follows the mouse (falling back to the data anchor on non-mousemove rebuilds);
    // `top` pins y to the canvas top; `follow-data` anchors at the hovered data point.
    const cursor = placement === 'cursor' ? context.hoverPosition : null
    let anchorX: number
    let anchorY: number
    let anchorWidth: number
    if (cursor) {
        anchorX = canvasLeft + cursor.x
        anchorY = canvasTop + cursor.y
        anchorWidth = 0
    } else if (placement === 'top') {
        anchorX = canvasLeft + context.position.x
        anchorY = canvasTop
        // Anchor at the band's right edge via the reference width + `right-start` so the tooltip
        // lands beside the bar, not over it. `flip()` handles overflow.
        anchorWidth = context.position.width ?? 0
    } else {
        anchorX = canvasLeft + context.position.x
        anchorY = canvasTop + context.position.y
        anchorWidth = 0
    }

    const virtualReference = useMemo<VirtualElement>(
        () => ({
            getBoundingClientRect() {
                const left = anchorX - anchorWidth / 2
                const right = anchorX + anchorWidth / 2
                return {
                    x: left,
                    y: anchorY,
                    width: anchorWidth,
                    height: 0,
                    top: anchorY,
                    right,
                    bottom: anchorY,
                    left,
                }
            },
        }),
        [anchorX, anchorY, anchorWidth]
    )

    const { refs, floatingStyles } = useFloating({
        placement: placement === 'follow-data' ? 'right' : 'right-start',
        strategy: 'fixed',
        middleware: TOOLTIP_MIDDLEWARE,
        // Re-run the middleware (notably `flip`/`shift`) once the portaled tooltip reaches its
        // real `max-content` size and whenever the page scrolls/resizes — without this the first
        // position is computed against a still-zero-width element, so `flip` never kicks in and
        // the tooltip can stay clipped off the right edge (e.g. on the last bar of a chart).
        whileElementsMounted: autoUpdate,
    })

    useLayoutEffect(() => {
        refs.setPositionReference(virtualReference)
    }, [virtualReference, refs])

    return (
        <FloatingPortal>
            <div
                ref={refs.setFloating}
                // Marker so useChartInteraction can identify events originating inside the
                // tooltip — it lives outside the chart wrapper via FloatingPortal, so DOM
                // ancestry can't be used to detect it.
                data-hog-charts-tooltip=""
                className={context.isPinned ? 'ph-no-capture hog-charts-tooltip--pinned' : 'ph-no-capture'}
                style={{
                    ...floatingStyles,
                    pointerEvents: context.isPinned ? 'auto' : 'none',
                    width: 'max-content',
                    zIndex,
                }}
            >
                {renderTooltip(context)}
            </div>
        </FloatingPortal>
    )
}
