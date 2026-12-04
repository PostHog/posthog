import { DOT_RADIUS, type MapLayout } from './choropleth-layout'

export interface ChoroplethPaint {
    /** Density fill per area, or null for an area without a positive value. */
    fills: (string | null)[]
    landColor: string
    borderColor: string
    countryBorderColor: string
}

function traceRings(ctx: CanvasRenderingContext2D, rings: Float32Array[], close: boolean): void {
    for (const ring of rings) {
        ctx.moveTo(ring[0], ring[1])
        for (let i = 2; i < ring.length; i += 2) {
            ctx.lineTo(ring[i], ring[i + 1])
        }
        if (close) {
            ctx.closePath()
        }
    }
}

export function drawChoropleth(ctx: CanvasRenderingContext2D, layout: MapLayout, paint: ChoroplethPaint): void {
    ctx.lineJoin = 'round'

    ctx.beginPath()
    for (const area of layout.areas) {
        traceRings(ctx, area.rings, true)
    }
    ctx.fillStyle = paint.landColor
    ctx.fill('evenodd')

    layout.areas.forEach((area, index) => {
        const fill = paint.fills[index]
        if (fill && area.rings.length > 0) {
            ctx.beginPath()
            traceRings(ctx, area.rings, true)
            ctx.fillStyle = fill
            ctx.fill('evenodd')
        }
    })

    ctx.beginPath()
    for (const area of layout.areas) {
        traceRings(ctx, area.rings, true)
    }
    ctx.strokeStyle = paint.borderColor
    ctx.lineWidth = 0.5
    ctx.stroke()

    if (layout.borders.length > 0) {
        ctx.beginPath()
        traceRings(ctx, layout.borders, false)
        ctx.strokeStyle = paint.countryBorderColor
        ctx.lineWidth = 0.75
        ctx.stroke()
    }

    layout.areas.forEach((area, index) => {
        const fill = paint.fills[index]
        if (area.dot && fill) {
            ctx.beginPath()
            ctx.arc(area.dot.x, area.dot.y, DOT_RADIUS, 0, Math.PI * 2)
            ctx.fillStyle = paint.landColor
            ctx.fill()
            ctx.fillStyle = fill
            ctx.fill()
            ctx.strokeStyle = paint.borderColor
            ctx.lineWidth = 1
            ctx.stroke()
        }
    })
}

export function drawChoroplethHover(
    ctx: CanvasRenderingContext2D,
    layout: MapLayout,
    index: number,
    { color, asDot, progress }: { color: string; asDot: boolean; progress: number }
): boolean {
    const area = layout.areas[index]
    if (!area) {
        return false
    }
    ctx.globalAlpha = progress
    ctx.beginPath()
    if (asDot && area.dot) {
        ctx.arc(area.dot.x, area.dot.y, DOT_RADIUS + 1.5, 0, Math.PI * 2)
    } else {
        traceRings(ctx, area.rings, true)
    }
    ctx.lineJoin = 'round'
    ctx.strokeStyle = color
    ctx.lineWidth = 1.5
    ctx.stroke()
    ctx.globalAlpha = 1
    return true
}
