import React from 'react'

import { AnnotationsOverlay, type AnnotationsOverlayProps } from './AnnotationsOverlay'

interface AnnotationsLayerProps {
    /** Numeric insight id used by the annotations logic. Pass `'new'` for unsaved insights. */
    insightNumericId: number | 'new'
    /** Per-data-point date strings; used for grouping annotations. */
    dates: string[]
    /** Series key whose bar should anchor annotations in compare-against-previous grouped
     *  bar layouts. Without it, annotations land on the band center (between current
     *  and previous bars) instead of the current-period bar. */
    seriesKey?: string
    /** Per-data-point date strings for the previous period in compare-against-previous
     *  layouts. When provided alongside `previousSeriesKey`, a second overlay renders
     *  previous-period annotations anchored on the previous-period bar. */
    previousDates?: string[]
    /** Series key for the previous-period bar. Required for previous-period annotations
     *  to anchor on the correct bar within each band. */
    previousSeriesKey?: string
    annotationsScope?: AnnotationsOverlayProps['annotationsScope']
    annotationsStyle?: AnnotationsOverlayProps['annotationsStyle']
}

// The annotation modal renders in a portal, but its events still bubble through this subtree to
// the chart, where they must not drive the crosshair or onPointClick.
const stopPointerPropagation = (e: React.MouseEvent<HTMLDivElement>): void => {
    e.stopPropagation()
}

// The chart clears its tooltip on a move over an interactive overlay, such as the quill annotations popover.
const stopMouseMoveOutsideInteractiveOverlay = (e: React.MouseEvent<HTMLDivElement>): void => {
    if (!(e.target instanceof Element && e.target.closest('[data-hog-charts-interactive-overlay]'))) {
        e.stopPropagation()
    }
}

export function AnnotationsLayer({
    insightNumericId,
    dates,
    seriesKey,
    previousDates,
    previousSeriesKey,
    annotationsScope,
    annotationsStyle,
}: AnnotationsLayerProps): React.ReactElement {
    return (
        <div
            onClick={stopPointerPropagation}
            onMouseMove={stopMouseMoveOutsideInteractiveOverlay}
            onMouseDown={stopPointerPropagation}
        >
            <AnnotationsOverlay
                dates={dates}
                seriesKey={seriesKey}
                insightNumericId={insightNumericId}
                annotationsScope={annotationsScope}
                annotationsStyle={annotationsStyle}
            />
            {previousDates && previousSeriesKey && (
                <AnnotationsOverlay
                    // Anchors on the previous-period bar, the left bar in each band.
                    dates={previousDates}
                    seriesKey={previousSeriesKey}
                    insightNumericId={insightNumericId}
                    kind="previous"
                    annotationsScope={annotationsScope}
                    annotationsStyle={annotationsStyle}
                />
            )}
        </div>
    )
}
