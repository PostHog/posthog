import type { BandSlot, ChartDimensions } from '../../core/types'
import type { ViolinShape } from './types'

/** Share of the slot half-width the widest part of a violin fills. */
const VIOLIN_WIDTH_RATIO = 0.95
/** Total sideways spread of the observation markers, as a share of the slot width. */
const POINT_SPREAD_RATIO = 0.16
/** Half-length of the median tick, as a share of the slot width. */
const MEDIAN_HALF_WIDTH_RATIO = 0.18
const GOLDEN_RATIO_CONJUGATE = 0.6180339887498949
const OUTLINE_WIDTH = 1
const MEDIAN_WIDTH = 3
const POINT_RADIUS = 2.5
const MEAN_RADIUS = 3.5

export interface PlacedViolin {
    shape: ViolinShape
    slot: BandSlot
}

export interface DrawViolinsOptions {
    /** Outline color, and the stroke of the mean marker. */
    color: string
    fillColor: string
    medianColor: string
    pointFillColor: string
    pointStrokeColor: string
    meanFillColor: string
}

type ValueToPixel = (value: number) => number

/** A stable offset in `[-0.5, 0.5)`, so that the markers do not move between repaints. */
function jitterOf(index: number): number {
    return ((index * GOLDEN_RATIO_CONJUGATE) % 1) - 0.5
}

function clipToPlot(ctx: CanvasRenderingContext2D, dimensions: ChartDimensions): void {
    ctx.beginPath()
    ctx.rect(dimensions.plotLeft, dimensions.plotTop, dimensions.plotWidth, dimensions.plotHeight)
    ctx.clip()
}

function traceOutline(ctx: CanvasRenderingContext2D, shape: ViolinShape, slot: BandSlot, y: ValueToPixel): void {
    const centerX = slot.x + slot.width / 2
    const halfWidth = (slot.width / 2) * VIOLIN_WIDTH_RATIO
    const { outline } = shape
    ctx.beginPath()
    ctx.moveTo(centerX + outline[0].width * halfWidth, y(outline[0].value))
    for (let i = 1; i < outline.length; i++) {
        ctx.lineTo(centerX + outline[i].width * halfWidth, y(outline[i].value))
    }
    for (let i = outline.length - 1; i >= 0; i--) {
        ctx.lineTo(centerX - outline[i].width * halfWidth, y(outline[i].value))
    }
    ctx.closePath()
}

/** Draws the filled outlines, the observation markers, the median ticks, then the mean markers on top.
 *  The outline tails extend past the extreme values, so the drawing is clipped to the plot. */
export function drawViolins(
    ctx: CanvasRenderingContext2D,
    violins: PlacedViolin[],
    y: ValueToPixel,
    dimensions: ChartDimensions,
    options: DrawViolinsOptions
): void {
    if (violins.length === 0) {
        return
    }
    const { color, fillColor, medianColor, pointFillColor, pointStrokeColor, meanFillColor } = options

    ctx.save()
    clipToPlot(ctx, dimensions)
    ctx.setLineDash([])
    ctx.lineWidth = OUTLINE_WIDTH
    ctx.fillStyle = fillColor
    ctx.strokeStyle = color
    for (const { shape, slot } of violins) {
        traceOutline(ctx, shape, slot, y)
        ctx.fill()
        ctx.stroke()
    }

    ctx.fillStyle = pointFillColor
    ctx.strokeStyle = pointStrokeColor
    for (const { shape, slot } of violins) {
        const centerX = slot.x + slot.width / 2
        for (let i = 0; i < shape.markers.length; i++) {
            ctx.beginPath()
            ctx.arc(
                centerX + jitterOf(i) * slot.width * POINT_SPREAD_RATIO,
                y(shape.markers[i]),
                POINT_RADIUS,
                0,
                Math.PI * 2
            )
            ctx.fill()
            ctx.stroke()
        }
    }

    ctx.strokeStyle = medianColor
    ctx.lineWidth = MEDIAN_WIDTH
    ctx.beginPath()
    for (const { shape, slot } of violins) {
        const centerX = slot.x + slot.width / 2
        const halfWidth = slot.width * MEDIAN_HALF_WIDTH_RATIO
        const medianY = y(shape.median)
        ctx.moveTo(centerX - halfWidth, medianY)
        ctx.lineTo(centerX + halfWidth, medianY)
    }
    ctx.stroke()

    ctx.fillStyle = meanFillColor
    ctx.strokeStyle = color
    ctx.lineWidth = OUTLINE_WIDTH * 1.5
    for (const { shape, slot } of violins) {
        ctx.beginPath()
        ctx.arc(slot.x + slot.width / 2, y(shape.mean), MEAN_RADIUS, 0, Math.PI * 2)
        ctx.fill()
        ctx.stroke()
    }
    ctx.restore()
}

/** Tints the violin under the cursor on the hover canvas. */
export function drawViolinHighlight(
    ctx: CanvasRenderingContext2D,
    shape: ViolinShape,
    slot: BandSlot,
    y: ValueToPixel,
    dimensions: ChartDimensions,
    color: string
): void {
    ctx.save()
    clipToPlot(ctx, dimensions)
    traceOutline(ctx, shape, slot, y)
    ctx.fillStyle = color
    ctx.fill()
    ctx.restore()
}
