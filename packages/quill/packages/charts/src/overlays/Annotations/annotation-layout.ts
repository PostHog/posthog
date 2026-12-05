import type { TimeInterval } from '../../utils/dates'
import { dayjs, parseDateInTimezone } from '../../utils/dayjs'

export interface ChartAnnotation {
    id: string | number
    /** The moment the annotation marks. A string without an offset is wall-clock time in the overlay's `timezone`. */
    date: string | number | Date
    /** A badge whose annotations carry exactly one distinct emoji shows it in place of the count. */
    emoji?: string | null
}

export type AnnotationsGroupingUnit = Extract<TimeInterval, 'second' | 'minute' | 'hour' | 'day'>

export interface AnnotationGroup<T extends ChartAnnotation> {
    /** Start of the group's date bucket, in epoch milliseconds. */
    time: number
    annotations: T[]
}

export interface AnnotationCluster<T extends ChartAnnotation> {
    /** Date bucket of the cluster's first badge, in epoch milliseconds. */
    time: number
    /** Date bucket of the last badge merged into the cluster. */
    endTime: number
    x: number
    /** Pixel x of the last badge merged into the cluster. */
    endX: number
    annotations: T[]
}

export interface AnnotationAddTarget {
    /** The tick's date, in epoch milliseconds. */
    time: number
    x: number
}

const MIN_BADGE_SPACING_PX = 24
/** Clusters anchor on their starting badge so a chain of near-adjacent badges
 *  can't keep absorbing each other into one oversized cluster spanning a wide date range. */
const MAX_CLUSTER_WIDTH_PX = 17

/** Week/month charts bucket annotations by day so distinct dates don't collapse into one badge. */
export function annotationsGroupingUnit(interval: TimeInterval): AnnotationsGroupingUnit {
    return interval === 'second' || interval === 'minute' || interval === 'hour' ? interval : 'day'
}

export function groupAnnotationsByDate<T extends ChartAnnotation>(
    annotations: T[],
    timezone: string,
    interval: TimeInterval
): AnnotationGroup<T>[] {
    const unit = annotationsGroupingUnit(interval)
    const groups = new Map<number, AnnotationGroup<T>>()
    for (const annotation of annotations) {
        const date =
            typeof annotation.date === 'string'
                ? parseDateInTimezone(annotation.date, timezone)
                : dayjs(annotation.date).tz(timezone)
        const time = date.startOf(unit).valueOf()
        if (Number.isNaN(time)) {
            continue
        }
        const group = groups.get(time)
        if (group) {
            group.annotations.push(annotation)
        } else {
            groups.set(time, { time, annotations: [annotation] })
        }
    }
    return [...groups.values()]
}

/** Fractional data-point index of a moment, e.g. Dec 15 on a monthly chart lands at index ~0.48
 *  between the Dec 1 and Jan 1 data points. Null before the first point. */
export function dataIndexAtTime(time: number, dates: string[], timezone: string): number | null {
    if (dates.length === 0) {
        return null
    }
    // Interpolate between the actual data points instead of assuming one point per interval:
    // SQL charts can skip dates or bucket coarser than the insight interval.
    // SQL charts can have tens of thousands of points, so binary search and parse only the dates it visits.
    const pointTime = (index: number): number => parseDateInTimezone(dates[index], timezone).valueOf()
    let nextIndex = 0
    let end = dates.length
    while (nextIndex < end) {
        const middle = (nextIndex + end) >> 1
        if (pointTime(middle) > time) {
            end = middle
        } else {
            nextIndex = middle + 1
        }
    }
    // Past the final point → snap onto it rather than extrapolating off the canvas.
    if (nextIndex === dates.length) {
        return dates.length - 1
    }
    if (nextIndex === 0) {
        return null
    }
    const previousTime = pointTime(nextIndex - 1)
    return nextIndex - 1 + (time - previousTime) / (pointTime(nextIndex) - previousTime)
}

function interpolatedPointX(dataIndex: number, pointsX: number[]): number | null {
    const floor = Math.floor(dataIndex)
    const fraction = dataIndex - floor
    const xFloor = pointsX[floor] ?? null
    if (xFloor === null) {
        return null
    }
    if (fraction === 0) {
        return xFloor
    }
    const xNext = pointsX[floor + 1] ?? null
    return xNext !== null ? xFloor + fraction * (xNext - xFloor) : xFloor
}

export interface AnnotationsLayoutInput {
    /** Date of every data point, index-aligned with `pointsX`. */
    dates: string[]
    /** Pixel x of every data point. */
    pointsX: number[]
    timezone: string
}

export function clusterAnnotations<T extends ChartAnnotation>(
    annotations: T[],
    interval: TimeInterval,
    { dates, pointsX, timezone }: AnnotationsLayoutInput
): AnnotationCluster<T>[] {
    const positioned = groupAnnotationsByDate(annotations, timezone, interval)
        .map((group) => {
            const dataIndex = dataIndexAtTime(group.time, dates, timezone)
            const x = dataIndex === null ? null : interpolatedPointX(dataIndex, pointsX)
            return dataIndex === null || x === null ? null : { ...group, dataIndex, x }
        })
        .filter((group): group is NonNullable<typeof group> => group !== null)
        .sort((a, b) => a.dataIndex - b.dataIndex)
        .sort((a, b) => a.x - b.x)

    const clusters: AnnotationCluster<T>[] = []
    for (const badge of positioned) {
        const last = clusters[clusters.length - 1]
        if (last && badge.x - last.x < MAX_CLUSTER_WIDTH_PX) {
            last.annotations = [...last.annotations, ...badge.annotations]
            last.endTime = badge.time
            last.endX = badge.x
        } else {
            clusters.push({
                time: badge.time,
                endTime: badge.time,
                x: badge.x,
                endX: badge.x,
                annotations: badge.annotations,
            })
        }
    }
    return clusters
}

/** One add target per visible x-axis tick, minus the ticks a cluster badge already covers. */
export function annotationAddTargets(
    /** Visible x-axis ticks, as indices into `pointsX`. */
    xTicks: number[],
    clusters: Pick<AnnotationCluster<ChartAnnotation>, 'x' | 'endX'>[],
    { dates, pointsX, timezone }: AnnotationsLayoutInput
): AnnotationAddTarget[] {
    if (xTicks.length < 2) {
        return []
    }
    // NOTE: If there are lots of points on the X axis, only one tick is rendered per n data points
    // so that the axis is readable. We use the data points' own pixel positions instead of just
    // taking the graph area width, because it's NOT guaranteed that the last tick is positioned at
    // the right edge of the graph area. We need to find out where it is.
    // Fall back to zero for resiliency against temporary chart inconsistencies during loading
    const firstTickX = pointsX[xTicks[0]] ?? 0
    const lastTickX = pointsX[xTicks[xTicks.length - 1]] ?? 0
    const tickIntervalPx = (lastTickX - firstTickX) / (xTicks.length - 1)

    const targets: AnnotationAddTarget[] = []
    xTicks.forEach((dateIndex, tickIndex) => {
        const date = dates[dateIndex]
        const time = date === undefined ? NaN : parseDateInTimezone(date, timezone).valueOf()
        if (Number.isNaN(time)) {
            return
        }
        const x = tickIndex * tickIntervalPx + firstTickX
        // Strict `<` on both sides mirrors the cluster merge criterion so the
        // suppression zone matches the merge zone exactly (no boundary gap).
        const overlapsCluster = clusters.some(
            (cluster) => x - cluster.x > -MIN_BADGE_SPACING_PX && x - cluster.endX < MIN_BADGE_SPACING_PX
        )
        if (!overlapsCluster) {
            targets.push({ time, x })
        }
    })
    return targets
}

/** More than one distinct emoji falls back to the count, regardless of which annotation carries it. */
export function sharedEmoji(annotations: ChartAnnotation[]): string | null {
    const distinctEmojis = new Set(
        annotations.map((annotation) => annotation.emoji).filter((emoji): emoji is string => !!emoji)
    )
    return distinctEmojis.size === 1 ? [...distinctEmojis][0] : null
}
