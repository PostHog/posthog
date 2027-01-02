/* eslint-disable react/forbid-dom-props -- pixel positions from the chart scales, colors from the chart theme */
import React, { useCallback, useMemo, useRef, useState } from 'react'

import { useChartLayout } from '../../core/chart-context'
import { originatesInInteractiveOverlay } from '../../core/dom-events'
import type { TimeInterval } from '../../utils/dates'
import { computeVisibleXLabels } from '../AxisLabels'
import {
    annotationAddTargets,
    annotationsGroupingUnit,
    clusterAnnotationGroups,
    groupAnnotationsByDate,
    sharedEmoji,
} from './annotation-layout'
import type { AnnotationsGroupingUnit, ChartAnnotation } from './annotation-layout'
import { AnnotationBadge } from './AnnotationBadge'
import { useAnnotationPopoverHover } from './use-annotation-popover-hover'

export type AnnotationsOverlayVariant = 'markers' | 'lines' | 'hover'

export interface AnnotationsPopoverContext<T extends ChartAnnotation = ChartAnnotation> {
    anchor: HTMLElement
    /** The annotations under the badge. Empty for an add target. */
    annotations: T[]
    /** Start of the badge's first date group and of its last. They differ when nearby badges merged into one. */
    dateRange: [Date, Date]
    /** The span of time one date group covers. */
    groupingUnit: AnnotationsGroupingUnit
    /** True once the badge was clicked. The popover then stays open until `onClose` is called. */
    locked: boolean
    onClose: () => void
    /** Attach to the popover element. The overlay keeps the popover open while the pointer travels to it. */
    popoverRef: React.MutableRefObject<HTMLDivElement | null>
    onMouseEnter: () => void
    onMouseLeave: () => void
    /** The overlay's own element. Treat a click inside it as a click inside the popover. */
    overlayRef: React.MutableRefObject<HTMLDivElement | null>
}

export interface AnnotationsOverlayProps<T extends ChartAnnotation = ChartAnnotation> {
    annotations: T[]
    /** Date of every data point, index-aligned with the chart's labels. Defaults to the labels. */
    dates?: string[]
    /** Annotations group by date in this timezone, and a date string without an offset is read in it. Defaults to UTC. */
    timezone?: string
    /** The span of time one data point covers. Defaults to a day. */
    interval?: TimeInterval
    /** Series whose bar anchors the badges in a grouped bar layout. Without it they sit on the band center. */
    seriesKey?: string
    /** `lines` draws a line above every badge, `hover` only above the open one, and the default `markers` none. */
    variant?: AnnotationsOverlayVariant
    /** Adds a badge on each x-axis tick, hidden until hovered, that opens the popover on a date with no annotation. */
    addTargets?: boolean
    /** Content for the hovered or clicked badge. The overlay does not position it, so anchor it on `context.anchor`. */
    popover?: (context: AnnotationsPopoverContext<T>) => React.ReactNode
}

const NO_ANNOTATIONS: never[] = []

// Annotation badges must not drive the chart's crosshair or onPointClick.
const stopPointerPropagation = (e: React.MouseEvent<HTMLDivElement>): void => {
    e.stopPropagation()
}

// The chart clears its tooltip on a move over an interactive overlay, so only those moves reach it.
const stopMouseMoveOutsideInteractiveOverlay = (e: React.MouseEvent<HTMLDivElement>): void => {
    if (!originatesInInteractiveOverlay(e)) {
        e.stopPropagation()
    }
}

/** Badges on a date x-axis, one per annotated date. The host supplies the annotations and the popover. */
export function AnnotationsOverlay<T extends ChartAnnotation = ChartAnnotation>({
    annotations,
    dates: datesProp,
    timezone = 'UTC',
    interval = 'day',
    seriesKey,
    variant = 'markers',
    addTargets = false,
    popover,
}: AnnotationsOverlayProps<T>): React.ReactElement {
    const { scales, dimensions, labels, axis, theme } = useChartLayout()
    const xTickFormatter = axis.xTickFormatter
    const dates = datesProp ?? labels

    const [activeTime, setActiveTime] = useState<number | null>(null)
    const [locked, setLocked] = useState(false)
    const deactivate = useCallback(() => setActiveTime(null), [])
    const hover = useAnnotationPopoverHover(deactivate)

    const overlayRef = useRef<HTMLDivElement | null>(null)
    const badgeRefs = useRef<Map<number, HTMLButtonElement>>(new Map())

    const xTicks = useMemo(
        () => computeVisibleXLabels(labels, scales.x, xTickFormatter).map((label) => label.index),
        // eslint-disable-next-line react-hooks/exhaustive-deps -- only `scales.x` is read; `scales` itself is unused.
        [labels, scales.x, xTickFormatter]
    )
    const layout = useMemo(
        () => ({ dates, timezone, pointsX: labels.map((label) => scales.x(label, seriesKey) ?? 0) }),
        // eslint-disable-next-line react-hooks/exhaustive-deps -- only `scales.x` is read; `scales` itself is unused.
        [dates, timezone, labels, scales.x, seriesKey]
    )
    // Grouped apart from the layout, so a resize keeps the identity of each badge's annotations.
    const groups = useMemo(
        () => groupAnnotationsByDate(annotations, timezone, interval),
        [annotations, timezone, interval]
    )
    const clusters = useMemo(() => clusterAnnotationGroups(groups, layout), [groups, layout])
    const targets = useMemo(
        () => (addTargets ? annotationAddTargets(xTicks, clusters, layout) : []),
        [addTargets, xTicks, clusters, layout]
    )

    const activeCluster = activeTime === null ? undefined : clusters.find((cluster) => cluster.time === activeTime)
    const activeEndTime = activeCluster?.endTime ?? activeTime
    const activeDateRange = useMemo(
        (): [Date, Date] | null =>
            activeTime === null || activeEndTime === null ? null : [new Date(activeTime), new Date(activeEndTime)],
        [activeTime, activeEndTime]
    )

    const color = theme.colors[0]
    const backgroundColor = theme.backgroundColor ?? 'white'
    const plotBottom = dimensions.plotTop + dimensions.plotHeight
    const lineClusters =
        variant === 'lines'
            ? clusters
            : variant === 'hover'
              ? clusters.filter((cluster) => cluster.time === activeTime)
              : []

    const badgeHandlers = (
        time: number
    ): Pick<React.ComponentProps<typeof AnnotationBadge>, 'onMouseEnter' | 'onMouseLeave' | 'onClick'> => ({
        onMouseEnter: () => {
            hover.cancel()
            if (!locked) {
                setActiveTime(time)
            }
        },
        onMouseLeave: (point) => {
            if (!locked) {
                hover.start(point)
            }
        },
        onClick: () => {
            if (!locked) {
                // A keyboard press reaches a badge that the pointer never hovered, so select it here too.
                setActiveTime(time)
                setLocked(true)
            } else if (activeTime === time) {
                setLocked(false)
            } else {
                setActiveTime(time)
            }
        },
    })

    const anchor = activeTime === null ? undefined : badgeRefs.current.get(activeTime)

    return (
        <div
            ref={overlayRef}
            data-attr="hog-chart-annotations"
            className="absolute top-0 left-0 pointer-events-auto"
            onClick={stopPointerPropagation}
            onMouseDown={stopPointerPropagation}
            onMouseMove={stopMouseMoveOutsideInteractiveOverlay}
        >
            {lineClusters.map((cluster) => (
                <div
                    key={`line-${cluster.time}`}
                    data-attr="hog-chart-annotation-line"
                    className="absolute pointer-events-none"
                    style={{
                        left: cluster.x,
                        top: dimensions.plotTop,
                        height: dimensions.plotHeight,
                        borderLeft: `1px dashed ${color}`,
                    }}
                />
            ))}
            {targets.map((target) => (
                <AnnotationBadge
                    key={`target-${target.time}`}
                    time={target.time}
                    x={target.x}
                    y={plotBottom}
                    count={0}
                    emoji={null}
                    active={activeTime === target.time}
                    locked={locked}
                    color={color}
                    backgroundColor={backgroundColor}
                    badgeRefs={badgeRefs}
                    {...badgeHandlers(target.time)}
                />
            ))}
            {clusters.map((cluster) => (
                <AnnotationBadge
                    key={`cluster-${cluster.time}`}
                    time={cluster.time}
                    x={cluster.x}
                    y={plotBottom}
                    count={cluster.annotations.length}
                    emoji={sharedEmoji(cluster.annotations)}
                    active={activeTime === cluster.time}
                    locked={locked}
                    color={color}
                    backgroundColor={backgroundColor}
                    badgeRefs={badgeRefs}
                    {...badgeHandlers(cluster.time)}
                />
            ))}
            {anchor &&
                activeDateRange &&
                popover?.({
                    anchor,
                    annotations: activeCluster?.annotations ?? NO_ANNOTATIONS,
                    dateRange: activeDateRange,
                    groupingUnit: annotationsGroupingUnit(interval),
                    locked,
                    onClose: () => {
                        hover.cancel()
                        setActiveTime(null)
                        setLocked(false)
                    },
                    popoverRef: hover.popupRef,
                    onMouseEnter: hover.cancel,
                    onMouseLeave: () => {
                        if (!locked) {
                            hover.leavePopup()
                        }
                    },
                    overlayRef,
                })}
        </div>
    )
}
